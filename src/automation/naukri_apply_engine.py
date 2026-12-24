from config.service_urls import service_url
import os
import asyncio
import hashlib
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
from playwright.async_api import Page, BrowserContext

from config.settings import settings
from src.automation.naukri_access import require_account, page_health, response_problem, watch_account_responses
from src.core.logger import logger
from src.core.locks import is_shutting_down
from src.core.profile_repository import ProfileRepository
from src.automation.browser_factory import BrowserFactory
from src.automation.workday_engine import WorkdayAutoApplyEngine
from src.automation.ats_engine import CustomATSEngine, AdaptiveExternalApplyEngine
from src.automation.pending_questions_manager import PendingQuestionsManager


class NaukriAutoApplyEngine:
    """Specialized Multi-Path Auto-Apply Engine for Naukri.com

    Supports 3 application paths:
      - Path 1: 1-Click Easy Apply (Direct in-app submission)
      - Path 2: In-App Application with Screening Questions / Chatbot Modal
      - Path 3: External Company Site / ATS Redirection with Auto-Login
    """

    def __init__(self, headless: Optional[bool] = None, dry_run: bool = True, allow_external_ats: bool = True):
        self.headless = settings.HEADLESS if headless is None else headless
        self.dry_run = dry_run
        self.allow_external_ats = allow_external_ats
        self.supervised = False
        self.profile_repo = ProfileRepository()
        self.profile = self.profile_repo.load()
        self.pending_mgr = PendingQuestionsManager()

    check_page_authenticated = staticmethod(page_health)

    async def apply_to_job(
        self,
        job_url: str,
        location: str = "",
        dry_run: Optional[bool] = None,
        excluded_companies: Optional[List[str]] = None,
        job_info: Optional[Dict[str, Any]] = None,
        allow_external_ats: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Execute full auto-apply pipeline for a specific Naukri job listing."""
        passed_job_info = dict(job_info or {})
        is_dry_run = self.dry_run if dry_run is None else dry_run
        effective_allow_external = self.allow_external_ats if allow_external_ats is None else allow_external_ats
        is_dubai = "dubai" in location.lower() or "uae" in location.lower()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Resolve excluded companies
        if excluded_companies is None:
            excluded_companies = self.profile_repo.get_excluded_companies()

        logger.info(f"Targeting Naukri Job URL: {job_url} (Location: {location}, DryRun: {is_dry_run})")

        from urllib.parse import urlparse as _urlparse
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.automation.submission_state import (
            ATTEMPT_CONFIRMED,
            ATTEMPT_PRE_SUBMISSION,
            ATTEMPT_SUBMITTED_UNCONFIRMED,
            ATTEMPT_UNKNOWN,
            advance_attempt_state,
            classify_attempt_state,
        )
        from src.core.locks import is_shutting_down

        if is_shutting_down():
            return {
                "job_url": job_url,
                "location": location,
                "dry_run": is_dry_run,
                "timestamp": timestamp,
                "path": "shutdown",
                "status": "failed",
                "error_type": "shutdown",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": False,
                "naukri_reached": False,
                "message": "Server shutting down before Naukri apply attempt.",
            }

        parsed_entry = _urlparse((job_url or "").strip())
        entry_host = (parsed_entry.hostname or "").lower()
        if parsed_entry.scheme.lower() != "https" or entry_host not in ("www.naukri.com", "naukri.com"):
            logger.warning(f"[NAUKRI-URL] Rejecting misrouted external URL from Naukri engine: {job_url}")
            return {
                "job_url": job_url,
                "location": location,
                "dry_run": is_dry_run,
                "timestamp": timestamp,
                "path": "external_unverified",
                "status": "failed",
                "error_type": "invalid_naukri_url",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": False,
                "naukri_reached": False,
                "message": f"Misrouted external URL ({entry_host or 'unknown'}) rejected from Naukri engine; preserve for manual review.",
            }

        pre_health = NaukriJobScraper.check_session_health()
        if not pre_health.get("healthy"):
            logger.warning(f"[NAUKRI-AUTH] {pre_health.get('message')}")
            return {
                "job_url": job_url,
                "location": location,
                "dry_run": is_dry_run,
                "timestamp": timestamp,
                "path": "auth_required",
                "status": "failed",
                "error_type": pre_health.get("reason", "session_expired"),
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": False,
                "naukri_reached": False,
                "message": pre_health.get("message"),
            }

        factory = BrowserFactory(platform_name="naukri", headless=self.headless)
        context, page = await factory.init_session()

        result = {
            "job_url": job_url,
            "location": location,
            "dry_run": is_dry_run,
            "timestamp": timestamp,
            "path": "unknown",
            "status": "failed",
            "clicked_apply": False,
            "naukri_reached": False,
            "attempt_state": ATTEMPT_PRE_SUBMISSION,
        }

        try:
            if self.supervised or vars(page).get("_naukri_expected"):
                watch_account_responses(page)
            logger.info("Navigating to Naukri job listing...")
            result["naukri_reached"] = True
            navigation = await page.goto(job_url, wait_until="domcontentloaded", timeout=45000)
            if getattr(navigation, "status", None) != 403:
                await asyncio.sleep(3)

            dom_health = await self.check_page_authenticated(page, navigation)
            if not dom_health.get("healthy"):
                logger.warning(f"[NAUKRI-AUTH] {dom_health.get('message')}")
                result["path"] = "auth_required"
                result["status"] = "failed"
                result["error_type"] = dom_health.get("reason", "session_expired")
                result["message"] = dom_health.get("message")
                return result

            # Guard against redirect-based URL validation bypass before interacting with the listing.
            landed_url = (page.url or "").lower()
            if "naukri.com/job-listings-" in job_url.lower() and landed_url:
                from urllib.parse import urlparse as _urlparse
                landed_host = (_urlparse(landed_url).hostname or "").lower()
                if landed_host not in ("www.naukri.com", "naukri.com"):
                    result["path"] = "redirect_mismatch"
                    result["status"] = "failed"
                    result["error_type"] = "redirect_mismatch"
                    result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                    result["message"] = f"Listing redirected off Naukri domain before Apply ({landed_host})."
                    return result
                exp_nums = re.findall(r"\d{6,}", job_url)
                land_nums = re.findall(r"\d{6,}", landed_url)
                if exp_nums and land_nums and exp_nums[-1] not in land_nums:
                    result["path"] = "redirect_mismatch"
                    result["status"] = "failed"
                    result["error_type"] = "redirect_mismatch"
                    result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                    result["message"] = "Listing redirected to a different Naukri job ID before Apply."
                    return result

            # Check for genuine expired/closed job listing text only after auth health passes
            # (never classify login walls, CAPTCHAs, or transient load failures as expired).
            try:
                body_snippet = ((await page.inner_text("body")) or "")[:3000].lower()
                if any(
                    tok in body_snippet
                    for tok in (
                        "job you are looking for is expired",
                        "this job is no longer available",
                        "no longer accepting applications",
                        "job has expired",
                        "this job has been closed",
                    )
                ):
                    logger.info(f"[NAUKRI-EXPIRED] Listing closed/expired: {job_url}")
                    result["path"] = "listing_expired"
                    result["status"] = "expired"
                    result["error_type"] = "listing_expired"
                    result["message"] = "Job listing is expired or closed on Naukri."
                    return result
            except Exception:
                pass

            # Check for explicit Naukri daily application quota exhaustion BEFORE clicking Apply
            quota_msg = await self._detect_daily_quota_limit(page)
            if quota_msg:
                logger.warning(f"[NAUKRI-QUOTA] Daily application quota exhausted before click: {quota_msg}")
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                q_shot = settings.SCREENSHOTS_DIR / f"naukri_quota_blocked_{timestamp}.png"
                try:
                    await page.screenshot(path=str(q_shot))
                    result["proof_screenshot"] = str(q_shot)
                except Exception:
                    pass
                result["path"] = "quota_blocked"
                result["status"] = "quota_blocked"
                result["quota_blocked"] = True
                result["error_type"] = "daily_quota_expired"
                result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                result["clicked_apply"] = False
                result["message"] = "Naukri daily application quota has expired (not submitted)."
                return result

            # Extract company name & verified recruiter/posted_by alias scoped to JD header
            comp_name, comp_state = await self._extract_jd_company_name(page)
            if comp_state == "ambiguous":
                logger.warning("[NAUKRI-COMPANY] Conflicting/ambiguous company metadata in JD header; aborting pre-submission.")
                result["path"] = "ambiguous_company_metadata"
                result["status"] = "failed"
                result["error_type"] = "ambiguous_company_metadata"
                result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                result["clicked_apply"] = False
                result["message"] = "Conflicting company metadata detected in JD header; aborting safely."
                return result

            posted_by_name = await self._extract_jd_posted_by(page)
            account_digest = await self._capture_authenticated_account_digest(page)
            passed_company = str(passed_job_info.get("company") or "").strip()
            generic_names = {"", "Enterprise AI", "Target Company", "Target Employer"}
            resolved_company = passed_company if passed_company not in generic_names else (comp_name or "Target Company")

            if excluded_companies:
                if not comp_name and passed_company in generic_names:
                    logger.warning("[NAUKRI-BLACKLIST] Company metadata missing while exclusion blacklist is active; aborting pre-submission.")
                    result["path"] = "missing_company_metadata"
                    result["status"] = "failed"
                    result["error_type"] = "missing_company_metadata"
                    result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                    result["clicked_apply"] = False
                    result["message"] = "Company name missing on target page while exclusion blacklist is active."
                    return result
                for check_comp in {c for c in (comp_name, resolved_company, posted_by_name) if c and c not in generic_names}:
                    if ProfileRepository.is_company_excluded(check_comp, excluded_companies):
                        logger.warning(
                            f"[EXCLUDED] Aborting application: Company '{check_comp}' is in exclusion blacklist."
                        )
                        result["path"] = "excluded_company"
                        result["status"] = "skipped"
                        result["message"] = f"Company '{check_comp}' matches candidate's company exclusion blacklist."
                        return result

            # Extract job card details for target-bound identity check BEFORE already_applied
            title_el = await page.query_selector("h1.jd-header-title, .styles_jd-header-title__rZwM1, [class*='jd-header-title']")
            dom_title = (await title_el.inner_text()).strip() if title_el else ""
            passed_title = str(passed_job_info.get("title") or "").strip()
            if passed_title and dom_title and passed_title.lower() not in dom_title.lower() and dom_title.lower() not in passed_title.lower():
                logger.warning(f"[NAUKRI-IDENTITY] Title mismatch: expected '{passed_title}', found '{dom_title}'")
                result["path"] = "identity_mismatch"
                result["status"] = "failed"
                result["error_type"] = "identity_mismatch"
                result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                result["clicked_apply"] = False
                result["message"] = f"Job title mismatch on target page ('{dom_title}' != '{passed_title}')."
                return result
            if passed_company not in generic_names and comp_name and passed_company.lower() not in comp_name.lower() and comp_name.lower() not in passed_company.lower():
                logger.warning(f"[NAUKRI-IDENTITY] Company mismatch: expected '{passed_company}', found '{comp_name}'")
                result["path"] = "identity_mismatch"
                result["status"] = "failed"
                result["error_type"] = "identity_mismatch"
                result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                result["clicked_apply"] = False
                result["message"] = f"Company mismatch on target page ('{comp_name}' != '{passed_company}')."
                return result

            # 1. Check if already applied (scoped, target-bound; ambiguous state neither submits nor permanently excludes)
            already_state = await self._assess_already_applied(page)
            if already_state == "already_applied":
                logger.info("Job listing is already applied. Skipping.")
                result["path"] = "already_applied"
                result["status"] = "skipped"
                result["message"] = "Application was already submitted previously."
                result["proof_screenshot"] = None
                return result
            if already_state == "ambiguous":
                logger.warning("[NAUKRI-ALREADY-APPLIED] Ambiguous already-applied state alongside active Apply control; aborting without permanent exclusion.")
                result["path"] = "ambiguous_already_applied"
                result["status"] = "failed"
                result["error_type"] = "ambiguous_already_applied"
                result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                result["clicked_apply"] = False
                result["message"] = "Ambiguous already-applied indicator alongside active Apply button; not submitted and not permanently excluded."
                result["proof_screenshot"] = None
                return result

            # Scoped JD eligibility check (experience & location) before clicking Apply
            jd_loc = str(passed_job_info.get("location") or "").strip()
            jd_exp = str(passed_job_info.get("experience") or "").strip()
            try:
                loc_el = await page.query_selector(".styles_jhc__loc___Du2H, [class*='jhc__loc'], .jd-header .loc, .jd-header-loc")
                if loc_el and await loc_el.is_visible():
                    jd_loc = (await loc_el.inner_text()).strip() or jd_loc
            except Exception:
                pass
            try:
                exp_el = await page.query_selector(".styles_jhc__exp__k_giM, [class*='jhc__exp'], .jd-header .exp, .jd-header-exp")
                if exp_el and await exp_el.is_visible():
                    jd_exp = (await exp_el.inner_text()).strip() or jd_exp
            except Exception:
                pass
            if jd_loc or jd_exp:
                profile = ProfileRepository().load()
                eligible, reason = NaukriJobScraper._is_job_relevant(
                    jd_loc, jd_exp, profile, target_location=location
                )
                if not eligible:
                    logger.info(f"[NAUKRI-ELIGIBILITY] Skipping ineligible job: {reason}")
                    result["path"] = "ineligible_jd"
                    result["status"] = "skipped"
                    result["error_type"] = "ineligible_jd"
                    result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                    result["clicked_apply"] = False
                    result["message"] = f"Job does not match candidate eligibility criteria: {reason}"
                    return result

            job_title = passed_title or dom_title or "GenAI Developer"
            nums = re.findall(r"\d{10,}", job_url)
            job_id = str(passed_job_info.get("job_id") or (nums[-1] if nums else abs(hash(job_url))))
            job_info = {
                "job_id": job_id,
                "title": job_title,
                "company": resolved_company,
                "posted_by": posted_by_name,
                "account_digest": account_digest,
                "url": job_url,
                "location": location or passed_job_info.get("location", ""),
                "attempt_started_at": datetime.now(timezone.utc).isoformat(),
            }

            def _restricted_external_result(detail: str) -> Dict[str, Any]:
                return {
                    "job_url": job_url,
                    "location": location,
                    "dry_run": is_dry_run,
                    "timestamp": timestamp,
                    "path": "external_ats_restricted",
                    "status": "skipped",
                    "error_type": "external_ats_restricted",
                    # A blocked redirect may follow a real Naukri click even though
                    # no external application was submitted.
                    "apply_click_started": bool(result.get("clicked_apply")),
                    "attempt_state": ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": False,
                    "message": detail,
                    "proof_screenshot": None,
                }

            # 2. Check if this is an external redirect directly or via button
            is_external_button = await self._is_external_apply_button(page)
            if is_external_button:
                if not effective_allow_external:
                    logger.info("[NAUKRI-DIRECT-ONLY] Skipping external company-site/ATS job before click/redirect.")
                    return _restricted_external_result(
                        "Skipped: External ATS / company-site application restricted in direct-only automated mode."
                    )
                logger.info("Detected External Apply (Path 3) trigger button on Naukri. Clicking to navigate...")
                popup_page_task = asyncio.create_task(self._wait_for_popup(context, timeout=8))
                external_btn = await self._locate_apply_button(page)
                if external_btn:
                    await external_btn.click()
                    await asyncio.sleep(4)
                popup_page = await popup_page_task
                target_page = popup_page or page
                result["attempt_state"] = advance_attempt_state(result.get("attempt_state"), ATTEMPT_UNKNOWN)
                return await self._execute_path_3_external(
                    context, target_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            # 3. Locate and click standard Apply button
            apply_btn = await self._locate_apply_button(page)
            if not apply_btn:
                raise RuntimeError("Could not identify an active Apply button on the job listing.")

            if is_shutting_down():
                result["path"] = "shutdown"
                result["status"] = "failed"
                result["error_type"] = "shutdown"
                result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                result["clicked_apply"] = False
                result["message"] = "Server shutting down before Apply click."
                return result

            logger.info("Located Apply button. Initiating application...")

            # Snapshot pre-click state so pre-existing 'Applied' text can never be treated as a new submission.
            pre_click_applied = await self._check_easy_apply_success(page, allow_applied_button=True, job_info=job_info)

            if is_dry_run:
                logger.info("DRY-RUN MODE: Apply button located and eligible; skipping real click.")
                return {
                    "job_url": job_url,
                    "location": location,
                    "dry_run": True,
                    "timestamp": timestamp,
                    "path": "path_1_easy_apply",
                    "status": "dry_run_verified",
                    "attempt_state": ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": False,
                    "naukri_reached": True,
                    "message": "Dry-run verified: Apply button located and eligible (not clicked).",
                    "proof_screenshot": None,
                }

            if self.supervised or vars(page).get("_naukri_expected"):
                blocked = await self._supervised_guard(page, clicked=False)
                if blocked:
                    return blocked
            # Register popup observer BEFORE clicking Apply so fast ATS redirects are never missed.
            popup_page_task = asyncio.create_task(self._wait_for_popup(context, timeout=8))

            try:
                await apply_btn.scroll_into_view_if_needed()
            except Exception:
                pass
            result["clicked_apply"] = True
            result["attempt_state"] = ATTEMPT_SUBMITTED_UNCONFIRMED
            job_info["submission_action_at"] = datetime.now(timezone.utc).isoformat()
            job_info["pre_apply_verified"] = (not pre_click_applied)
            await apply_btn.click(force=True)

            # Poll concurrently for popup, external redirect, fresh Easy Apply confirmation, or questionnaire
            # instead of sleeping blindly and missing transient confirmation toasts.
            poll_steps = 16  # 16 * 0.5s = 8.0s bounded wait
            for _ in range(poll_steps):
                if self.supervised or vars(page).get("_naukri_expected"):
                    blocked = await self._supervised_guard(page, clicked=True)
                    if blocked:
                        if not popup_page_task.done():
                            popup_page_task.cancel()
                        return blocked
                if popup_page_task.done():
                    try:
                        popup_page = popup_page_task.result()
                    except Exception:
                        popup_page = None
                    if popup_page:
                        if not effective_allow_external:
                            try:
                                await popup_page.close()
                            except Exception:
                                pass
                            logger.info("[NAUKRI-DIRECT-ONLY] Skipping unexpected external ATS popup before Path 3.")
                            return _restricted_external_result(
                                "Skipped: External ATS popup restricted in direct-only automated mode."
                            )
                        logger.info("Apply button opened external portal popup. Switching to Path 3.")
                        result["attempt_state"] = advance_attempt_state(result.get("attempt_state"), ATTEMPT_UNKNOWN)
                        return await self._execute_path_3_external(
                            context, popup_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                        )

                current_url = (page.url or "").lower()
                if current_url and "naukri.com" not in current_url:
                    if not popup_page_task.done():
                        popup_page_task.cancel()
                    if not effective_allow_external:
                        logger.info(f"[NAUKRI-DIRECT-ONLY] Skipping external ATS redirect ({current_url}) before Path 3.")
                        return _restricted_external_result(
                            "Skipped: External ATS redirect restricted in direct-only automated mode."
                        )
                    logger.info(f"Page navigated to external ATS ({current_url}). Switching to Path 3.")
                    result["attempt_state"] = advance_attempt_state(result.get("attempt_state"), ATTEMPT_UNKNOWN)
                    return await self._execute_path_3_external(
                        context, page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                    )

                is_success = await self._check_easy_apply_success(
                    page, allow_applied_button=(not pre_click_applied), job_info=job_info
                )
                if is_success:
                    if not popup_page_task.done():
                        popup_page_task.cancel()
                    logger.info("Path 1 (1-Click Easy Apply) succeeded!")
                    result["path"] = "path_1_easy_apply"
                    result["status"] = "applied"
                    result["attempt_state"] = ATTEMPT_CONFIRMED
                    result["message"] = "1-Click Easy Apply completed directly using your authenticated Naukri profile."
                    result["proof_screenshot"] = None
                    return result

                has_questionnaire = await self._detect_in_app_questionnaire(page)
                if has_questionnaire:
                    if not popup_page_task.done():
                        popup_page_task.cancel()
                    logger.info("Detected In-App Questionnaire / Chatbot Modal. Executing Path 2...")
                    result["attempt_state"] = advance_attempt_state(result.get("attempt_state"), ATTEMPT_UNKNOWN)
                    questionnaire = await self._execute_path_2_questionnaire(
                        page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                    )
                    # Drawer-level clicked_apply refers to the final submit, not the opening click.
                    return {**questionnaire, "apply_click_started": True}

                quota_msg = await self._detect_daily_quota_limit(page)
                if quota_msg:
                    if not popup_page_task.done():
                        popup_page_task.cancel()
                    logger.warning(f"[NAUKRI-QUOTA] Daily application quota rejection observed after Apply click: {quota_msg}")
                    settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                    q_shot = settings.SCREENSHOTS_DIR / f"naukri_quota_blocked_{timestamp}.png"
                    try:
                        await page.screenshot(path=str(q_shot))
                        result["proof_screenshot"] = str(q_shot)
                    except Exception:
                        pass
                    result["path"] = "quota_blocked"
                    result["status"] = "quota_blocked"
                    result["quota_blocked"] = True
                    result["error_type"] = "daily_quota_expired"
                    # Explicit portal rejection proves non-submission for this click.
                    result["attempt_state"] = ATTEMPT_PRE_SUBMISSION
                    result["message"] = "Naukri daily application quota has expired (not submitted)."
                    return result

                await asyncio.sleep(0.5)

            if not popup_page_task.done():
                popup_page_task.cancel()
            else:
                try:
                    popup_page = popup_page_task.result()
                    if popup_page:
                        if not effective_allow_external:
                            try:
                                await popup_page.close()
                            except Exception:
                                pass
                            logger.info("[NAUKRI-DIRECT-ONLY] Skipping unexpected external ATS popup before Path 3.")
                            return _restricted_external_result(
                                "Skipped: External ATS popup restricted in direct-only automated mode."
                            )
                        logger.info("Apply button opened external portal popup. Switching to Path 3.")
                        result["attempt_state"] = advance_attempt_state(result.get("attempt_state"), ATTEMPT_UNKNOWN)
                        return await self._execute_path_3_external(
                            context, popup_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                        )
                except Exception:
                    pass

            # 5. Live mode must never mark 'applied' without portal confirmation
            if is_dry_run:
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["attempt_state"] = ATTEMPT_CONFIRMED
                result["message"] = "Apply flow verified in safe dry-run mode."
                result["proof_screenshot"] = None
                return result

            # Bounded read-only JD/history fallback when immediate toast was not caught
            fb_ok, fb_shot, fb_src = await self._verify_submission_fallback(
                page, job_info=job_info, timestamp=timestamp, pre_apply_verified=(not pre_click_applied)
            )
            if fb_ok:
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["attempt_state"] = ATTEMPT_CONFIRMED
                result["proof_screenshot"] = fb_shot
                result["message"] = f"Live application verified via {fb_src}."
                return result

            # Capture diagnostic screenshot & sanitized DOM snippet for unconfirmed live clicks (never click Apply twice).
            settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            uncertain_shot = settings.SCREENSHOTS_DIR / f"naukri_uncertain_{timestamp}.png"
            try:
                await page.screenshot(path=str(uncertain_shot))
                result["proof_screenshot"] = str(uncertain_shot)
            except Exception:
                result["proof_screenshot"] = None
            try:
                p_url = _urlparse(page.url or "")
                sanitized_url = f"{p_url.scheme}://{p_url.hostname}{p_url.path}" if p_url.hostname else ""
                body_diag = ((await page.inner_text("body")) or "")[:240].replace("\n", " ").strip()
                body_diag = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[email]", body_diag)
                body_diag = re.sub(r"\b(?:\+?\d[\d\s\-]{8,}\d)\b", "[phone]", body_diag)
                dom_summary = None
                eval_fn = getattr(page, "evaluate", None)
                if callable(eval_fn):
                    try:
                        dom_summary = await eval_fn(
                            """() => {
                                const nodes = Array.from(document.querySelectorAll('div,section,span,p,h1,h2,h3'));
                                const hit = nodes.reverse().find(n => (n.innerText || '').toLowerCase().includes('applied to') && (n.innerText || '').length < 400);
                                if (!hit) return null;
                                return {tag: hit.tagName, id: hit.id || '', cls: String(hit.className || ''), parentCls: hit.parentElement ? String(hit.parentElement.className || '') : ''};
                            }"""
                        )
                    except Exception:
                        dom_summary = None
                result["dom_diag"] = f"url={sanitized_url} banner={dom_summary} body={body_diag}"
                logger.warning(f"[NAUKRI-DIAG] Unconfirmed click sanitized DOM: {result['dom_diag'][:320]}")
            except Exception:
                pass
            result["path"] = "path_1_easy_apply"
            result["status"] = "uncertain"
            result["uncertain"] = True
            result["attempt_state"] = ATTEMPT_SUBMITTED_UNCONFIRMED
            result["message"] = "Apply button clicked, but portal confirmation could not be verified."
            return result

        except Exception as e:
            logger.error(f"Error during Naukri auto-apply sequence: {e}")
            settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            err_proof = settings.SCREENSHOTS_DIR / f"naukri_apply_error_{timestamp}.png"
            try:
                await page.screenshot(path=str(err_proof))
                result["proof_screenshot"] = str(err_proof)
            except Exception:
                pass
            cur_state = result.get("attempt_state")
            if result.get("clicked_apply"):
                cur_state = advance_attempt_state(cur_state, ATTEMPT_SUBMITTED_UNCONFIRMED)
            if (not is_dry_run) and cur_state in (ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_UNKNOWN, ATTEMPT_CONFIRMED):
                # Never mark post-click or Path 2/3 mid-flight exceptions as safe to retry in Live Mode.
                result["status"] = "uncertain"
                result["uncertain"] = True
                result["attempt_state"] = cur_state
            else:
                result["status"] = "error"
                result["attempt_state"] = cur_state or ATTEMPT_PRE_SUBMISSION
            result["message"] = str(e)
            return result

        finally:
            await factory.close()

    async def sync_resume_to_naukri(self) -> Dict[str, Any]:
        """Upload active candidate resume directly to authenticated Naukri profile."""
        from src.automation.naukri_scraper import NaukriJobScraper
        pre_health = NaukriJobScraper.check_session_health()
        if not pre_health.get("healthy"):
            raise RuntimeError(pre_health.get("message") or "Naukri session is not verified.")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        pdf_path = ProfileRepository.get_persistent_resume_path() or self.profile_repo.get_resume_path()
        logger.info(f"Initiating resume upload to Naukri profile: {pdf_path.name}")

        factory = BrowserFactory(platform_name="naukri", headless=self.headless)
        context, page = await factory.init_session()

        try:
            profile_url = service_url('https_www_naukri_com_mnjuser_profile')
            logger.info(f"Navigating to Naukri Profile: {profile_url}")
            navigation = await page.goto(profile_url, wait_until="domcontentloaded", timeout=45000)
            if getattr(navigation, "status", None) != 403:
                await asyncio.sleep(4)

            # Check if session loaded
            health = await self.check_page_authenticated(page, navigation)
            if not health["healthy"]:
                raise RuntimeError(health["message"])

            # Locate file input element on profile
            file_input = None
            for sel in ["input#attachCV", "input[type='file'][id*='attach']", "input[type='file'][id*='resume']", "input.fileUpload", "input[type='file']"]:
                try:
                    cand = await page.wait_for_selector(sel, timeout=3000)
                    if cand:
                        file_input = cand
                        break
                except Exception:
                    continue

            if not file_input:
                update_btn = await page.query_selector("a:has-text('Update resume'), span:has-text('Update resume'), .updateResume")
                if update_btn:
                    await require_account(page)
                    await update_btn.click()
                    await asyncio.sleep(1)
                file_input = await page.wait_for_selector("input[type='file']", timeout=10000)

            if not file_input:
                raise RuntimeError("Could not find file upload element on Naukri profile page.")

            logger.info(f"Setting input file to {pdf_path}...")
            await require_account(page)
            await file_input.set_input_files(str(pdf_path))
            logger.info("Uploaded file. Waiting for Naukri to process and confirm...")
            await asyncio.sleep(5)

            await require_account(page)
            # Proof screenshot
            proof = settings.LOGS_DIR / f"naukri_resume_sync_{timestamp}.png"
            await page.screenshot(path=str(proof))
            logger.info(f"Proof captured at: {proof}")

            # Only explicit Naukri verification can publish refreshed state.

            return {
                "status": "success",
                "filename": pdf_path.name,
                "message": f"Successfully synced and uploaded '{pdf_path.name}' to your live Naukri profile!",
                "proof_screenshot": f"/logs/{proof.name}?t={datetime.now().timestamp()}",
            }

        except Exception as e:
            logger.error(f"Error syncing resume to Naukri: {e}")
            err_proof = settings.LOGS_DIR / f"naukri_resume_sync_error_{timestamp}.png"
            try:
                await page.screenshot(path=str(err_proof))
            except Exception:
                pass
            return {
                "status": "error",
                "message": str(e),
                "proof_screenshot": f"/logs/{err_proof.name}?t={datetime.now().timestamp()}" if err_proof.exists() else None,
            }
        finally:
            await factory.close()

    # =========================================================================
    # PATH 1 HELPERS
    # =========================================================================
    async def _supervised_guard(self, page, *, clicked):
        health = await self.check_page_authenticated(page)
        quota = await self._detect_daily_quota_limit(page) if health["healthy"] else None
        if health["healthy"] and not quota:
            return None
        return {
            "status": "quota_blocked" if quota else ("uncertain" if clicked else "failed"),
            "path": "quota_blocked" if quota else "auth_required",
            "error_type": "daily_quota_expired" if quota else health["reason"],
            "quota_blocked": bool(quota), "uncertain": clicked, "clicked_apply": clicked,
            "attempt_state": "submission_attempted" if clicked else "pre_submission",
            "message": "Portal quota warning." if quota else health["message"],
        }

    @staticmethod
    async def _detect_daily_quota_limit(page: Page) -> Optional[str]:
        """Detect explicit Naukri daily application quota banners or messages."""
        quota_phrases = (
            "your daily quota has been expired",
            "daily quota has been expired",
            "daily apply quota",
            "daily application limit",
            "maximum applications per day",
            "quota exceeded",
        )
        try:
            body_text = ((await page.inner_text("body")) or "")[:3000].lower()
            for phrase in quota_phrases:
                if phrase in body_text:
                    return phrase
        except Exception:
            pass
        for sel in ("[role='alert']", ".err-msg", ".error-msg", ".quota-msg", "[class*='error']", "[class*='alert']"):
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    txt = ((await el.inner_text()) or "").strip().lower()
                    for phrase in quota_phrases:
                        if phrase in txt:
                            return phrase
            except Exception:
                pass
        return None

    async def verify_quota_available(
        self,
        probe_url: Optional[str] = None,
        *,
        operator_authorized: bool = False,
    ) -> Dict[str, Any]:
        """Read-only Naukri quota availability check; never submits or clears without positive evidence."""
        from src.automation.naukri_scraper import NaukriJobScraper

        health = NaukriJobScraper.check_session_health()
        if not health.get("healthy"):
            return {"available": False, "verified": False, "reason": health.get("reason", "session_expired"), "message": health.get("message")}

        if not operator_authorized:
            return {
                "available": False,
                "verified": False,
                "reason": "operator_authorization_required",
                "message": "Explicit operator authorization is required before verifying Naukri quota state.",
            }

        target = probe_url or service_url("https_www_naukri_com_mnjuser_profile")
        parsed = urlparse(target)
        if (parsed.scheme != "https" or parsed.netloc.lower() not in ("www.naukri.com", "naukri.com")
                or not (parsed.path.rstrip("/") == "/mnjuser/profile" or re.fullmatch(r"/job-listings-[^/]+", parsed.path))):
            return {"available": False, "verified": False, "reason": "invalid_url",
                    "message": "Use a Naukri profile or job listing for the read-only check."}
        factory = BrowserFactory(platform_name="naukri", headless=self.headless)
        _, page = await factory.init_session()
        try:
            watch_account_responses(page)
            navigation = await page.goto(target, wait_until="domcontentloaded", timeout=30000)
            if getattr(navigation, "status", None) != 403:
                await asyncio.sleep(2)
            dom_health = await self.check_page_authenticated(page, navigation)
            if not dom_health.get("healthy"):
                return {"available": False, "verified": False, "reason": dom_health.get("reason", "session_expired"), "message": dom_health.get("message")}
            q_msg = await self._detect_daily_quota_limit(page)
            if vars(page).get("_naukri_denied"):
                return {"available": False, "verified": False, "reason": "access_denied",
                        "message": "Naukri denied access. Quota unknown."}
            if not q_msg and vars(page).get("_naukri_expected") and urlparse(page.url).path.rstrip("/") == "/mnjuser/profile":
                from src.automation.naukri_session import remaining_today
                count = await remaining_today(page)
                final = await self.check_page_authenticated(page)
                if not final["healthy"]:
                    return {"available": False, "verified": False, "reason": final["reason"], "message": final["message"]}
                if count is not None:
                    return {"available": count > 0, "verified": True, "remaining": count,
                            "reason": "remaining_today" if count else "daily_quota_expired",
                            "message": f"Naukri reported {count} applications remaining today."}
            if q_msg:
                return {"available": False, "verified": True, "reason": "daily_quota_expired", "message": f"Naukri quota restriction active: {q_msg}"}
        except Exception:
            return {"available": False, "verified": False, "reason": "network_error",
                    "message": "Quota verification could not be completed."}
        finally:
            await factory.close()

        return {
            "available": False,
            "verified": False,
            "reason": "unverified_without_positive_evidence",
            "message": (
                "No positive quota evidence. Remaining capacity is unknown."
            ),
        }

    async def _extract_jd_company_name(self, page: Page) -> tuple[str, str]:
        """Extract visible, target-bound company name from Naukri JD header without sidebar/rating leakage."""
        selectors = [
            "[class*='jhc__jd-top-head'] [class*='jd-header-comp-name'] > a",
            "[class*='jd-header-comp-name'] > a",
            "a.comp-name",
            ".jd-header-comp-name > a",
            ".jd-header-comp-name",
            "[class*='jd-header-comp-name']",
        ]
        found: Dict[str, str] = {}
        for sel in selectors:
            els = []
            try:
                els = await page.query_selector_all(sel)
            except Exception:
                els = []
            if not els:
                try:
                    one = await page.query_selector(sel)
                    if one is not None:
                        els = [one]
                except Exception:
                    els = []

            for el in els:
                try:
                    if not await el.is_visible():
                        continue
                except Exception:
                    pass
                try:
                    in_sidebar = await el.evaluate(
                        "e => !!e.closest('.similar-jobs, .sim-jobs, .srp-jobtuple-wrapper, [class*=\"similar\"], [class*=\"recommend\"], [class*=\"sidebar\"], [class*=\"rating-wrapper\"]')"
                    )
                    if in_sidebar:
                        continue
                except Exception:
                    pass
                try:
                    href = ((await el.get_attribute("href")) or "").lower()
                    if "ambitionbox.com" in href:
                        continue
                except Exception:
                    pass
                try:
                    raw_txt = (await el.inner_text()) or ""
                except Exception:
                    continue
                first_line = next((ln.strip() for ln in raw_txt.splitlines() if ln.strip()), "")
                if not first_line or len(first_line) > 100:
                    continue
                low = first_line.lower()
                if "reviews" in low and any(ch.isdigit() for ch in low):
                    continue
                if low in {"target company", "target employer", "enterprise ai"}:
                    continue
                found.setdefault(low, first_line)

            # Once link-level selector(s) yield a valid company, don't mix with outer container selectors
            if found and sel.endswith("> a"):
                break

        if len(found) > 1:
            return "", "ambiguous"
        if len(found) == 1:
            return next(iter(found.values())), "ok"
        return "", "missing"

    async def _assess_already_applied(self, page: Page) -> str:
        """Assess target-bound already-applied state: 'already_applied', 'ambiguous', or 'not_applied'."""
        # Preserve compatibility when tests mock _check_already_applied directly.
        if type(self)._check_already_applied is not NaukriAutoApplyEngine._check_already_applied or (
            "_check_already_applied" in getattr(self, "__dict__", {})
        ):
            return "already_applied" if await self._check_already_applied(page) else "not_applied"
        return await self._evaluate_already_applied_dom(page)

    async def _evaluate_already_applied_dom(self, page: Page) -> str:
        """Inspect scoped JD apply-header controls for target-bound already-applied evidence."""
        scoped_selectors = [
            "#already-applied",
            "button#already-applied",
            ".already-applied",
            "button.already-applied",
            "[class*='jhc__apply'] #already-applied",
            ".jd-header #already-applied",
            ".jd-header button:has-text('Already Applied')",
            ".jd-header span:has-text('Already Applied')",
            "[class*='jhc__apply'] button:has-text('Already Applied')",
            "[class*='jhc__apply'] span:has-text('Already Applied')",
            "[class*='jhc__apply'] :is(button, span, div):has-text('You have already applied')",
            ".jd-header .already-applied",
            "[class*='jd-header'] button:has-text('Already Applied')",
            "[class*='jd-header'] span:has-text('Already Applied')",
            "button:has-text('Already Applied')",
            "span:has-text('Already Applied')",
        ]
        matched_target = False
        for sel in scoped_selectors:
            try:
                els = await page.query_selector_all(sel)
                for el in els:
                    if not await el.is_visible():
                        continue
                    txt = " ".join(((await el.inner_text()) or "").split())
                    if not txt or len(txt) > 80:
                        continue
                    low = txt.lower()
                    is_trusted_applied_el = await el.evaluate(
                        "e => (e.id || '').toLowerCase() === 'already-applied' || (!!e.classList && e.classList.contains('already-applied'))"
                    )
                    if "already applied" not in low and "you have already applied" not in low:
                        if not (is_trusted_applied_el and low == "applied"):
                            continue
                    in_sidebar = await el.evaluate(
                        "e => !!e.closest('.similar-jobs, .sim-jobs, .srp-jobtuple-wrapper, [class*=\"similar\"], [class*=\"recommend\"], [class*=\"sidebar\"]')"
                    )
                    if in_sidebar:
                        continue
                    matched_target = True
                    break
                if matched_target:
                    break
            except Exception:
                pass

        if not matched_target:
            return "not_applied"

        active_apply = await self._locate_apply_button(page)
        if active_apply is not None:
            return "ambiguous"
        return "already_applied"

    async def _check_already_applied(self, page: Page) -> bool:
        """Check if target JD header shows an unambiguous 'Already Applied' badge or button."""
        return (await self._evaluate_already_applied_dom(page)) == "already_applied"

    async def _locate_apply_button(self, page: Page):
        """Find the prominent apply button on the Naukri job listing."""
        selectors = [
            "button#apply-button",
            "button.apply-button",
            "button:has-text('Apply')",
            "a#apply-button",
            "a.apply-button",
            "a:has-text('Apply')",
            "[data-automation-id='apply-button']",
        ]
        for sel in selectors:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_visible():
                    try:
                        if await btn.is_disabled():
                            continue
                    except Exception:
                        pass
                    try:
                        txt = ((await btn.inner_text()) or "").strip().lower()
                        if "already applied" in txt:
                            continue
                    except Exception:
                        pass
                    return btn
            except Exception:
                pass
        return None

    async def _check_easy_apply_success(
        self,
        page: Page,
        allow_applied_button: bool = True,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Check if a genuine Naukri Easy Apply confirmation banner, toast, or button transition appeared."""
        url_lower = (page.url or "").lower()
        if any(tok in url_lower for tok in ("nlogin", "/login", "captcha", "access-denied")):
            return False

        # Reject mismatched job ID if URL clearly belongs to a different Naukri job listing.
        target_jid = str((job_info or {}).get("job_id") or "").strip()
        if target_jid and target_jid.isdigit() and len(target_jid) >= 6 and "job-listings" in url_lower:
            url_nums = re.findall(r"\d{6,}", url_lower)
            if url_nums and target_jid not in url_nums:
                return False

        # Restrict to application-specific toast/status containers (never bare page-wide :has-text
        # that can match job descriptions or sidebars).
        toast_selectors = [
            ".apply-message",
            ".success-message",
            ".applied-msg",
            ".apply-success-container",
            ".apply-banner",
            ".naukri-toast",
            "[class*='apply-status']",
            "[class*='toast']",
            "span:has-text('Applied to')",
            "div:has-text('Applied to')",
        ]
        negative_phrases = (
            "unsuccessful",
            "not applied",
            "failed",
            "could not",
            "unable to",
            "error",
            "try again",
            "already applied",
            "expired",
            "closed",
        )
        confirm_phrases = (
            "applied to",
            "application sent",
            "successfully applied",
            "applied successfully",
            "you have applied",
        )

        def _norm_text(raw: str) -> str:
            return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (raw or "").lower())).strip()

        target_title = _norm_text(str((job_info or {}).get("title") or ""))
        target_comp = _norm_text(str((job_info or {}).get("company") or ""))

        for sel in toast_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    try:
                        in_sidebar = await el.evaluate(
                            "e => !!e.closest('.similar-jobs, .sim-jobs, .srp-jobtuple-wrapper, [class*=\"similar\"], [class*=\"recommend\"], [class*=\"sidebar\"]')"
                        )
                        if in_sidebar:
                            continue
                    except Exception:
                        pass
                    raw_txt = (await el.inner_text()).strip().lower()
                    # Extract the scoped confirmation heading before promotional Pro-upsell footer text.
                    heading_txt = raw_txt.splitlines()[0].strip() if raw_txt else ""
                    for promo_marker in ("power up your applies", "what you will get", "become a pro"):
                        if promo_marker in heading_txt:
                            heading_txt = heading_txt.split(promo_marker, 1)[0].strip()
                    if not heading_txt or len(heading_txt) > 160:
                        continue
                    if any(neg in heading_txt for neg in negative_phrases):
                        continue
                    if len(raw_txt) <= 160 and any(neg in raw_txt for neg in negative_phrases):
                        continue
                    if any(phrase in heading_txt for phrase in confirm_phrases):
                        if "applied to " in heading_txt:
                            after = heading_txt.split("applied to ", 1)[1].strip(" .!:\n\t\"'")
                            is_generic = _norm_text(after) in (
                                "this job",
                                "the job",
                                "this role",
                                "the role",
                                "this position",
                                "position",
                                "job",
                            )
                            if not is_generic:
                                if not target_title:
                                    continue
                                if " at " in after:
                                    role_part, comp_part = after.split(" at ", 1)
                                else:
                                    role_part, comp_part = after, ""
                                if _norm_text(role_part) != target_title:
                                    continue
                                if comp_part and (not target_comp or _norm_text(comp_part) != target_comp):
                                    continue
                        return True
            except Exception:
                pass

        if allow_applied_button:
            for sel in ("button:has-text('Applied')", ".already-applied", "[class*='already-applied']"):
                try:
                    el = await page.query_selector(sel)
                    if el and await el.is_visible():
                        try:
                            in_sidebar = await el.evaluate(
                                "e => !!e.closest('.similar-jobs, .sim-jobs, .srp-jobtuple-wrapper, [class*=\"similar\"], [class*=\"recommend\"], [class*=\"sidebar\"]')"
                            )
                            if in_sidebar:
                                continue
                        except Exception:
                            pass
                        txt = (await el.inner_text()).strip().lower()
                        if txt == "applied" or "already applied" in txt or "applied on" in txt:
                            return True
                except Exception:
                    pass
        return False

    # =========================================================================
    # PATH 2: IN-APP QUESTIONNAIRE & CHATBOT ANSWERING
    # =========================================================================
    async def _detect_in_app_questionnaire(self, page: Page) -> bool:
        """Detect if clicking apply opened an in-app questionnaire drawer or chatbot."""
        modal_selectors = [
            ".chatbot-container",
            ".chatbot_Drawer",
            "form#chatbot-form",
            "div[class*='chatbot']",
            ".apply-message-container",
            ".qna-container",
            "div[class*='chatbotDrawer']",
            ".apply-dialog",
            ".bot-container",
        ]
        container = None
        for sel in modal_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    container = el
                    break
            except Exception:
                pass

        if not container:
            return False

        # Must contain actual questions or interactive input elements inside active drawer
        interactive_selectors = [
            ".chips-wrap",
            ".chip",
            "button.quick-reply-btn",
            ".radio-btn-container",
            "input[type='radio']",
            "input[type='text']",
            "input[type='number']",
            "input[class*='input']",
            "div[contenteditable='true']",
            "[role='textbox']",
            "textarea",
            ".bot-question-text",
            ".chat-question",
            ".quesText",
            ".botMessage",
            ".botMsg",
            "div[class*='botMsg']",
            ".question-title",
        ]
        for isel in interactive_selectors:
            try:
                iel = await container.query_selector(isel)
                if iel and await iel.is_visible():
                    return True
            except Exception:
                pass

        return False

    @staticmethod
    def _is_context_loss_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(
            tok in msg
            for tok in (
                "dom.describenode",
                "cannot find context with specified id",
                "execution context was destroyed",
                "element is not attached",
                "node is detached",
            )
        )

    async def _resolve_active_drawer(self, page: Page):
        """Resolve the currently visible Path 2 questionnaire drawer fresh on each step."""
        for sel in (
            ".chatbot-container",
            ".chatbot_Drawer",
            "form#chatbot-form",
            "div[class*='chatbot']",
            ".apply-dialog",
            ".qna-container",
        ):
            try:
                cand = await page.query_selector(sel)
                if cand and await cand.is_visible():
                    return cand
            except Exception:
                pass
        return None

    @staticmethod
    def _hash_account_id(raw: Any) -> str:
        val = str(raw or "").strip()
        if not val:
            return ""
        return hashlib.sha256(val.encode("utf-8")).hexdigest()

    @classmethod
    def _extract_account_id_from_payload(cls, payload: Any) -> str:
        if not isinstance(payload, dict):
            return ""
        dash = payload.get("dashBoard") if isinstance(payload.get("dashBoard"), dict) else {}
        for cand in (
            dash.get("profileId"),
            dash.get("userId"),
            dash.get("resId"),
            dash.get("username"),
            payload.get("profileId"),
            payload.get("userId"),
            payload.get("resId"),
            payload.get("username"),
        ):
            if cand and str(cand).strip():
                return cls._hash_account_id(cand)
        return ""

    async def _capture_authenticated_account_digest(self, page: Page, observed_digest: str = "") -> str:
        """Capture a hashed account-specific identifier from authenticated Naukri state/API (never generic DOM or cookies)."""
        if vars(page).get("_naukri_denied"):
            return ""
        if observed_digest:
            return observed_digest
        if vars(page).get("_naukri_expected"):
            # Reuse current account evidence. Never follow a denial with another request.
            identity = vars(page).get("_naukri_identity")
            return identity[1] if identity and identity[1] == page._naukri_expected else ""
        try:
            url_str = (page.url or "").lower()
            parsed = urlparse(url_str)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not (host == "naukri.com" or host.endswith(".naukri.com")):
                return ""
            eval_fn = getattr(page, "evaluate", None)
            if not callable(eval_fn):
                return ""
            raw_id = await eval_fn(
                """async () => {
                    try {
                        const st = window.__INITIAL_STATE__ || window.__NUXT__ || null;
                        if (st && typeof st === 'object') {
                            const u = st.user || st.userDetails || st.dashBoard || st.profile || {};
                            const cid = u.profileId || u.resId || u.userId || u.encId || u.username || '';
                            if (cid) return String(cid);
                        }
                        const ctrl = new AbortController();
                        const tid = setTimeout(() => ctrl.abort(), 2000);
                        const resp = await fetch('/cloudgateway-mynaukri/resman-aggregator-services/v1/users/self/dashboard?properties=userDetails', {
                            credentials: 'include',
                            headers: { appid: '107', systemid: 'Naukri', clientid: 'd3skt0p', accept: 'application/json' },
                            signal: ctrl.signal
                        });
                        clearTimeout(tid);
                        if (resp && resp.status === 200 && !resp.redirected &&
                            resp.headers.get('content-type')?.split(';')[0] === 'application/json') {
                            const j = await resp.json();
                            const d = (j && j.dashBoard) || j || {};
                            const cid = d.profileId || d.userId || d.resId || d.username || '';
                            if (cid) return String(cid);
                        }
                    } catch (e) {}
                    return '';
                }"""
            )
            return self._hash_account_id(raw_id)
        except Exception:
            return ""

    async def _extract_jd_posted_by(self, page: Page) -> str:
        """Extract verified 'Posted by <Recruiter>' alias strictly from the JD header."""
        try:
            eval_fn = getattr(page, "evaluate", None)
            if not callable(eval_fn):
                return ""
            raw = await eval_fn(
                """() => {
                    const roots = Array.from(document.querySelectorAll('.jd-header, [class*="jd-header"], [class*="jhc__"]'));
                    for (const r of roots) {
                        if (r.closest('.similar-jobs, .sim-jobs, [class*="similar"], [class*="recommend"], [class*="sidebar"]')) continue;
                        const txt = (r.innerText || '');
                        const m = txt.match(/posted\\s+by\\s+([^\\n|·•]+)/i);
                        if (m && m[1]) return m[1].trim();
                    }
                    return '';
                }"""
            )
            cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
            if cleaned.lower() in ("", "target company", "recruiter", "naukri"):
                return ""
            return cleaned
        except Exception:
            return ""

    @staticmethod
    def _parse_naukri_ts_utc(raw: str) -> tuple[Optional[datetime], bool]:
        """Parse Naukri history timestamp into UTC datetime; returns (dt_utc, has_time)."""
        val = str(raw or "").strip()
        if not val:
            return None, False
        ist = timezone(timedelta(hours=5, minutes=30))
        low = val.lower()
        if "just now" in low or "today" in low:
            return datetime.now(timezone.utc), False
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(val, fmt).replace(tzinfo=ist)
                return dt.astimezone(timezone.utc), True
            except ValueError:
                pass
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ist)
            return dt.astimezone(timezone.utc), ("T" in val or ":" in val)
        except Exception:
            pass
        for fmt in ("%d %b '%y", "%d %b %Y", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(val, fmt).replace(tzinfo=ist)
                return dt.astimezone(timezone.utc), False
            except ValueError:
                pass
        return None, False

    async def _verify_submission_fallback(
        self,
        page: Page,
        *,
        job_info: Optional[Dict[str, Any]] = None,
        timestamp: str = "",
        pre_apply_verified: bool = False,
        attempt_started_at: Optional[datetime] = None,
        submission_action_at: Optional[datetime] = None,
    ) -> tuple[bool, Optional[str], str]:
        """Bounded read-only JD/history confirmation fallback after possible submission."""
        info = dict(job_info or {})
        target_jid = str(info.get("job_id") or "").strip()
        target_url = str(info.get("url") or "").strip()
        norm_fn = lambda s: re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(s or "").lower())).strip()
        target_title = norm_fn(info.get("title"))
        allowed_comps = {norm_fn(c) for c in (info.get("company"), info.get("posted_by")) if norm_fn(c)}
        expected_acct = str(info.get("account_digest") or "").strip()

        action_utc = submission_action_at
        if action_utc is None and info.get("submission_action_at"):
            action_utc, _ = self._parse_naukri_ts_utc(str(info.get("submission_action_at")))
        if action_utc is None:
            action_utc = attempt_started_at
        if action_utc is None and info.get("attempt_started_at"):
            action_utc, _ = self._parse_naukri_ts_utc(str(info.get("attempt_started_at")))
        if action_utc is None:
            logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=missing_action_timestamp jid={target_jid}")
            return False, None, "missing_action_timestamp"
        if action_utc.tzinfo is None:
            action_utc = action_utc.replace(tzinfo=timezone.utc)
        action_sec = action_utc.replace(microsecond=0)

        if not pre_apply_verified or not target_jid or not target_url or "naukri.com/job-listings-" not in target_url.lower():
            logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=unverified_preconditions jid={target_jid}")
            return False, None, "unverified_preconditions"

        if not expected_acct:
            logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=missing_account_identity jid={target_jid}")
            return False, None, "missing_account_identity"

        try:
            if vars(page).get("_naukri_denied"):
                return False, None, "auth_lost"
            navigation = await page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            if getattr(navigation, "status", None) == 403:
                return False, None, "auth_lost"
            # Bounded wait for Naukri SPA apply-header hydration (#already-applied / #apply-button)
            for _ in range(7):
                hydrated = False
                for h_sel in ("#already-applied", ".already-applied", "#apply-button", "#company-site-button"):
                    try:
                        h_el = await page.query_selector(h_sel)
                        if h_el and await h_el.is_visible():
                            hydrated = True
                            break
                    except Exception:
                        pass
                if hydrated:
                    break
                await asyncio.sleep(0.5)
            auth = await self.check_page_authenticated(page, navigation)
            if auth.get("reason") == "auth_unverified" and await self._detect_daily_quota_limit(page):
                return False, None, "quota_blocked"
            # A script-only portal can still prove the exact account via its dashboard.
            # Only missing DOM evidence may defer to the mandatory digest comparison below.
            if not auth.get("healthy") and auth.get("reason") != "auth_unverified":
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=auth_lost step=jd jid={target_jid}")
                return False, None, "auth_lost"
            if await self._detect_daily_quota_limit(page):
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=quota_blocked step=jd jid={target_jid}")
                return False, None, "quota_blocked"
            landed = (page.url or "").lower()
            land_nums = re.findall(r"\d{6,}", landed)
            if land_nums and target_jid not in land_nums:
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=redirect_mismatch step=jd jid={target_jid}")
                return False, None, "redirect_mismatch"
            jd_acct = await self._capture_authenticated_account_digest(page)
            if not jd_acct or jd_acct != expected_acct:
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=account_identity_mismatch step=jd jid={target_jid}")
                return False, None, "account_identity_mismatch"
            if pre_apply_verified and await self._assess_already_applied(page) == "already_applied":
                logger.info(f"[NAUKRI-CONFIRM] fallback_confirmed source=jd_already_applied jid={target_jid} acct_match=True")
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                shot = settings.SCREENSHOTS_DIR / f"naukri_confirmed_jd_{timestamp}.png"
                try:
                    await page.screenshot(path=str(shot))
                    return True, str(shot), "jd_already_applied"
                except Exception:
                    return True, None, "jd_already_applied"
        except Exception:
            pass

        if not target_title or not allowed_comps:
            logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=missing_target_identity jid={target_jid}")
            return False, None, "missing_target_identity"

        captured_records: List[Dict[str, Any]] = []
        desc_events: Dict[str, List[Dict[str, str]]] = {}
        observed_hist_acct = {"digest": ""}
        pending_tasks: List[asyncio.Task] = []
        schema_errors = 0

        def _is_valid_naukri_api(url_str: str) -> bool:
            try:
                parsed = urlparse(url_str or "")
                host = (parsed.hostname or "").lower()
                if parsed.scheme != "https" or not (host == "naukri.com" or host.endswith(".naukri.com")):
                    return False
                path_low = (parsed.path or "").lower()
                return any(tok in path_low for tok in ("applyapi/v5/history", "applyapi/v3/history-description", "users/self/dashboard", "myapply"))
            except Exception:
                return False

        def _on_response(resp):
            try:
                nonlocal schema_errors
                if _is_valid_naukri_api(resp.url or "") and resp.request.resource_type in ("fetch", "xhr"):
                    if response_problem(resp, api=True):
                        schema_errors += 1
                    else:
                        pending_tasks.append(asyncio.create_task(_read_json(resp)))
            except Exception:
                pass

        async def _read_json(resp):
            nonlocal schema_errors
            try:
                payload = await resp.json()
                resp_url = resp.url or ""
                path_low = urlparse(resp_url).path.lower()
                if not isinstance(payload, dict) and not isinstance(payload, list):
                    schema_errors += 1
                    return
                if "users/self/dashboard" in path_low:
                    dig = self._extract_account_id_from_payload(payload)
                    if dig:
                        observed_hist_acct["digest"] = dig
                    return
                if "history-description" in path_low:
                    if not isinstance(payload, dict):
                        schema_errors += 1
                        return
                    jd_det = payload.get("jobDetails") if isinstance(payload.get("jobDetails"), dict) else {}
                    q_jid = (parse_qs(urlparse(resp_url).query).get("jobId") or [""])[0].strip()
                    det_jid = str(jd_det.get("jobId") or jd_det.get("job_id") or "").strip()
                    if q_jid and det_jid and q_jid != det_jid:
                        schema_errors += 1
                        return
                    rec_jid = det_jid or q_jid
                    st_list = payload.get("status")
                    if not rec_jid or not isinstance(st_list, list):
                        schema_errors += 1
                        return
                    entries = [x for x in st_list if isinstance(x, dict)]
                    if entries:
                        desc_events.setdefault(rec_jid, []).extend(entries)
                    return

                if isinstance(payload, dict):
                    matched_list = False
                    for key in ("applyDetails", "jobs", "data", "applies", "jobList", "history"):
                        if key in payload:
                            val = payload.get(key)
                            if isinstance(val, list):
                                captured_records.extend(x for x in val if isinstance(x, dict))
                                matched_list = True
                            else:
                                schema_errors += 1
                    if not matched_list:
                        schema_errors += 1
                elif isinstance(payload, list):
                    captured_records.extend(x for x in payload if isinstance(x, dict))
            except Exception:
                schema_errors += 1

        on_fn = getattr(page, "on", None)
        if callable(on_fn):
            on_fn("response", _on_response)
        try:
            if vars(page).get("_naukri_denied"):
                return False, None, "auth_lost"
            navigation = await page.goto("https://www.naukri.com/myapply/historypage", wait_until="domcontentloaded", timeout=25000)
            if getattr(navigation, "status", None) == 403:
                return False, None, "auth_lost"
            await asyncio.sleep(2.0)
            if pending_tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*list(pending_tasks), return_exceptions=True), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
            if schema_errors:
                return False, None, "malformed_history_schema"
            auth = await page_health(page, navigation, history_evidence=bool(captured_records))
            if not auth.get("healthy") and auth.get("reason") != "auth_unverified":
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=auth_lost step=history jid={target_jid}")
                return False, None, "auth_lost"
            if await self._detect_daily_quota_limit(page):
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=quota_blocked step=history jid={target_jid}")
                return False, None, "quota_blocked"

            hist_acct = await self._capture_authenticated_account_digest(page, observed_digest=observed_hist_acct["digest"])
            if not hist_acct or hist_acct != expected_acct:
                logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason=account_identity_mismatch step=history jid={target_jid} has_hist_acct={bool(hist_acct)}")
                return False, None, "account_identity_mismatch"

            now_sec = datetime.now(timezone.utc).replace(microsecond=0)
            max_upper_utc = now_sec + timedelta(seconds=5)

            for rec in captured_records:
                rec_id = str(rec.get("jobId") or rec.get("job_id") or rec.get("id") or "").strip()
                if rec_id != target_jid:
                    continue
                r_title = norm_fn(rec.get("title") or rec.get("jobTitle"))
                r_comp = norm_fn(rec.get("companyName") or rec.get("company"))
                if r_title != target_title or not r_comp or not any(c == r_comp or c in r_comp or r_comp in c for c in allowed_comps if len(c) >= 2):
                    continue

                ev_list = desc_events.get(target_jid, [])
                if ev_list:
                    has_neg = any(any(neg in str(e.get("statusValue") or "").lower() for neg in ("not applied", "failed", "rejected", "expired", "withdrawn")) for e in ev_list)
                    if has_neg:
                        continue
                    for ev in ev_list:
                        st_val = str(ev.get("statusValue") or "").lower()
                        if not any(pos in st_val for pos in ("applied", "application sent", "submitted")):
                            continue
                        ts_utc, has_time = self._parse_naukri_ts_utc(str(ev.get("dateTime") or ev.get("modifiedDate") or ""))
                        if ts_utc and has_time and (action_sec <= ts_utc <= max_upper_utc):
                            logger.info(f"[NAUKRI-CONFIRM] fallback_confirmed source=applyapi_history_desc jid={target_jid} acct_match=True")
                            settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                            shot = settings.SCREENSHOTS_DIR / f"naukri_confirmed_hist_{timestamp}.png"
                            try:
                                await page.screenshot(path=str(shot))
                                return True, str(shot), "myapply_history_api"
                            except Exception:
                                return True, None, "myapply_history_api"
                    continue

                r_status = str(rec.get("status") or rec.get("applyStatus") or "").lower()
                if any(neg in r_status for neg in ("not applied", "failed", "rejected", "expired", "withdrawn", "saved")):
                    continue
                if r_status and not any(pos in r_status for pos in ("applied", "application sent", "submitted")):
                    continue
                r_date_raw = str(rec.get("applyDate") or rec.get("appliedDate") or rec.get("dateTime") or rec.get("date") or "").strip()
                ts_utc, has_time = self._parse_naukri_ts_utc(r_date_raw)
                if ts_utc and has_time and (action_sec <= ts_utc <= max_upper_utc):
                    logger.info(f"[NAUKRI-CONFIRM] fallback_confirmed source=applyapi_history_v5 jid={target_jid} acct_match=True")
                    settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                    shot = settings.SCREENSHOTS_DIR / f"naukri_confirmed_hist_{timestamp}.png"
                    try:
                        await page.screenshot(path=str(shot))
                        return True, str(shot), "myapply_history_api"
                    except Exception:
                        return True, None, "myapply_history_api"
        except Exception:
            pass
        finally:
            for t in pending_tasks:
                if not t.done():
                    t.cancel()
            try:
                rem_fn = getattr(page, "remove_listener", None)
                if callable(rem_fn):
                    rem_fn("response", _on_response)
            except Exception:
                pass
        reason = "malformed_history_schema" if (schema_errors > 0 and not captured_records) else "unconfirmed"
        logger.info(f"[NAUKRI-CONFIRM] fallback_rejected reason={reason} jid={target_jid} acct_match=True records={len(captured_records)} desc_keys={len(desc_events)} schema_errors={schema_errors}")
        return False, None, reason

    async def _execute_path_2_questionnaire(
        self,
        page: Page,
        is_dubai: bool,
        dry_run: bool,
        timestamp: str,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Iteratively answer screening questions in the Naukri chatbot/drawer."""
        from src.automation.submission_state import (
            ATTEMPT_CONFIRMED,
            ATTEMPT_PRE_SUBMISSION,
            ATTEMPT_SUBMITTED_UNCONFIRMED,
        )

        from src.core.locks import is_shutting_down

        logger.info("Executing Path 2: Answering in-app screening questions...")
        answered_questions = []
        submitted_in_drawer = False
        last_prompt = None
        unchanged_prompt_count = 0
        saw_drawer_initially = (await self._resolve_active_drawer(page)) is not None
        if job_info is not None and not job_info.get("account_digest"):
            job_info["account_digest"] = await self._capture_authenticated_account_digest(page)

        if dry_run:
            logger.info("DRY-RUN MODE: Questionnaire detected; skipping interactions and submission.")
            return {
                "path": "path_2_in_app_questionnaire",
                "status": "dry_run_verified",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": False,
                "message": "Dry-run verified: In-app questionnaire detected (answers not submitted).",
                "questions_answered": [],
                "proof_screenshot": None,
                "dry_run": True,
            }

        max_steps = 15
        for step in range(max_steps):
            if is_shutting_down():
                logger.warning("Server shutting down during Path 2 questionnaire; stopping safely.")
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if submitted_in_drawer else "failed",
                    "uncertain": bool(submitted_in_drawer),
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": submitted_in_drawer,
                    "message": "Server shutting down during screening questionnaire.",
                    "questions_answered": answered_questions,
                    "dry_run": dry_run,
                }

            await asyncio.sleep(0.25)

            if self.supervised or vars(page).get("_naukri_expected"):
                blocked = await self._supervised_guard(page, clicked=True)
                if blocked:
                    return blocked

            # Check if finished (once per step)
            if await self._check_easy_apply_success(page, job_info=job_info):
                logger.info("Questionnaire submitted and verified successfully!")
                break

            if dry_run and step >= 3:
                logger.info("DRY-RUN MODE: Form questionnaire populated. Final submission skipped.")
                break

            readiness_state, modal_container, q_text = await self._wait_for_questionnaire_step_ready(
                page,
                step=step,
                saw_drawer_initially=saw_drawer_initially,
                job_info=job_info,
            )
            if readiness_state == "shutdown":
                logger.warning("Server shutting down during Path 2 questionnaire; stopping safely.")
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if submitted_in_drawer else "failed",
                    "uncertain": bool(submitted_in_drawer),
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": submitted_in_drawer,
                    "message": "Server shutting down during screening questionnaire.",
                    "questions_answered": answered_questions,
                    "dry_run": dry_run,
                }
            if readiness_state == "success":
                logger.info("Questionnaire submitted and verified successfully!")
                break
            if dry_run and step >= 3:
                logger.info("DRY-RUN MODE: Form questionnaire populated. Final submission skipped.")
                break
            if readiness_state == "drawer_gone":
                if submitted_in_drawer and not dry_run:
                    fb_ok, fb_shot, fb_src = await self._verify_submission_fallback(
                        page, job_info=job_info, timestamp=timestamp, pre_apply_verified=True
                    )
                    if fb_ok:
                        logger.info(f"Questionnaire submission verified via fallback ({fb_src}).")
                        return {
                            "path": "path_2_in_app_questionnaire",
                            "status": "applied",
                            "attempt_state": ATTEMPT_CONFIRMED,
                            "clicked_apply": True,
                            "message": f"Successfully completed {len(answered_questions)} screening questions (verified via {fb_src}).",
                            "questions_answered": answered_questions,
                            "proof_screenshot": fb_shot,
                            "dry_run": dry_run,
                        }
                diag_shot = await self._capture_path2_diagnostic(
                    page, page, reason="drawer_removed_or_navigated", timestamp=timestamp, step=step, q_text=last_prompt or ""
                )
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if submitted_in_drawer else "failed",
                    "uncertain": bool(submitted_in_drawer),
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": submitted_in_drawer,
                    "message": "Questionnaire drawer disappeared after submit without confirmation.",
                    "questions_answered": answered_questions,
                    "proof_screenshot": diag_shot,
                    "dry_run": dry_run,
                }
            if readiness_state == "context_lost":
                if await self._check_easy_apply_success(page, job_info=job_info):
                    break
                if submitted_in_drawer and not dry_run:
                    fb_ok, fb_shot, fb_src = await self._verify_submission_fallback(
                        page, job_info=job_info, timestamp=timestamp, pre_apply_verified=True
                    )
                    if fb_ok:
                        return {
                            "path": "path_2_in_app_questionnaire",
                            "status": "applied",
                            "attempt_state": ATTEMPT_CONFIRMED,
                            "clicked_apply": True,
                            "message": f"Successfully completed {len(answered_questions)} screening questions (verified via {fb_src}).",
                            "questions_answered": answered_questions,
                            "proof_screenshot": fb_shot,
                            "dry_run": dry_run,
                        }
                post_click_ambiguous = bool(submitted_in_drawer or (not dry_run and bool((job_info or {}).get("submission_action_at"))))
                diag_shot = await self._capture_path2_diagnostic(
                    page, page, reason="context_destroyed", timestamp=timestamp, step=step, q_text=last_prompt or ""
                )
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if post_click_ambiguous else "failed",
                    "uncertain": post_click_ambiguous,
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if post_click_ambiguous else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": post_click_ambiguous,
                    "message": "Questionnaire context destroyed before confirmation.",
                    "questions_answered": answered_questions,
                    "proof_screenshot": diag_shot,
                    "dry_run": dry_run,
                }

            scope = modal_container or page
            is_profile_update_banner = await self._has_profile_update_intro_banner(scope) if (step == 0 and not dry_run) else False
            if step == 0 and not dry_run and (readiness_state.startswith("timeout_") or is_profile_update_banner):
                # Post-Easy-Apply profile-update chatbots can appear after Naukri already accepted the application.
                # Verify only with trusted same-account, exact-job submission evidence; never infer from intro text alone.
                confirmed, conf_shot, conf_src = await self._verify_post_apply_with_trusted_evidence(
                    page, job_info=job_info, timestamp=timestamp
                )
                if confirmed:
                    logger.info(f"Post-Apply profile-update chatbot detected after verified submission ({conf_src}).")
                    return {
                        "path": "path_1_easy_apply",
                        "status": "applied",
                        "attempt_state": ATTEMPT_CONFIRMED,
                        "clicked_apply": True,
                        "message": f"1-Click Easy Apply completed (post-submission profile-update chatbot verified via {conf_src}).",
                        "questions_answered": answered_questions,
                        "proof_screenshot": conf_shot,
                        "dry_run": dry_run,
                    }
                if is_profile_update_banner and bool((job_info or {}).get("submission_action_at")):
                    diag_shot = await self._capture_path2_diagnostic(
                        page, scope, reason="post_apply_profile_update_unconfirmed", timestamp=timestamp, step=step, q_text=q_text or (last_prompt or "")
                    )
                    return {
                        "path": "path_2_in_app_questionnaire",
                        "status": "uncertain",
                        "uncertain": True,
                        "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
                        "clicked_apply": True,
                        "message": "Post-Apply profile-update drawer appeared after Apply click, but submission could not be confirmed; marked uncertain to prevent duplicate apply.",
                        "questions_answered": answered_questions,
                        "proof_screenshot": diag_shot,
                        "dry_run": dry_run,
                    }

            if readiness_state.startswith("timeout_"):
                if await self._check_easy_apply_success(page, job_info=job_info):
                    break
                post_click_ambiguous = bool(submitted_in_drawer or (not dry_run and bool((job_info or {}).get("submission_action_at"))))
                diag_shot = await self._capture_path2_diagnostic(
                    page, scope, reason=readiness_state, timestamp=timestamp, step=step, q_text=q_text or (last_prompt or "")
                )
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if post_click_ambiguous else "failed",
                    "uncertain": post_click_ambiguous,
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if post_click_ambiguous else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": post_click_ambiguous,
                    "message": f"Questionnaire did not become ready ({readiness_state}); stopped safely without guessing.",
                    "questions_answered": answered_questions,
                    "proof_screenshot": diag_shot,
                    "dry_run": dry_run,
                }

            if q_text == "":
                if await self._check_easy_apply_success(page, job_info=job_info):
                    break
                post_click_ambiguous = bool(submitted_in_drawer or (not dry_run and bool((job_info or {}).get("submission_action_at"))))
                diag_shot = await self._capture_path2_diagnostic(
                    page, page, reason="empty_prompt_context_lost", timestamp=timestamp, step=step, q_text=last_prompt or ""
                )
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if post_click_ambiguous else "failed",
                    "uncertain": post_click_ambiguous,
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if post_click_ambiguous else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": post_click_ambiguous,
                    "message": "Questionnaire drawer lost context or had no active question.",
                    "questions_answered": answered_questions,
                    "proof_screenshot": diag_shot,
                    "dry_run": dry_run,
                }
            if q_text == last_prompt:
                unchanged_prompt_count += 1
                if unchanged_prompt_count >= 2:
                    logger.warning(f"Questionnaire stalled on unchanged prompt '{q_text}' ({unchanged_prompt_count} retries); aborting loop safely.")
                    diag_shot = await self._capture_path2_diagnostic(
                        page, scope, reason="stalled_unchanged_prompt", timestamp=timestamp, step=step, q_text=q_text
                    )
                    return {
                        "path": "path_2_in_app_questionnaire",
                        "status": "uncertain" if submitted_in_drawer else "failed",
                        "uncertain": bool(submitted_in_drawer),
                        "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                        "clicked_apply": submitted_in_drawer,
                        "message": f"Questionnaire stalled on repeated prompt '{q_text}' without advancing.",
                        "questions_answered": answered_questions,
                        "proof_screenshot": diag_shot,
                        "dry_run": dry_run,
                    }
            else:
                last_prompt = q_text
                unchanged_prompt_count = 0

            logger.info(f"Questionnaire Step {step + 1} Prompt: '{q_text}'")

            from src.automation.pending_questions_manager import is_non_answerable_question
            if q_text and is_non_answerable_question(q_text):
                logger.warning(f"Non-answerable verification/chrome prompt detected: '{q_text}'. Aborting questionnaire.")
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "failed",
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": submitted_in_drawer,
                    "message": f"Portal presented non-answerable prompt '{q_text}' (not submitted).",
                    "dry_run": dry_run,
                }

            # 1. Check for Radio Buttons or Clickable Chips inside scope (prefer actual input/label controls)
            chips = await scope.query_selector_all(
                "input[type='radio'], label.ssrc__label, .singleselect-radiobutton-container label, "
                ".radio-btn-container label, label.radio-label, .options-wrap button, .quick-reply-btn, "
                ".ssrc__radio-btn-container, .chips-wrap span, .chip"
            )
            visible_chips = []
            chip_texts = []
            for c in chips:
                if await c.is_visible():
                    if await self._is_control_disabled(c):
                        continue
                    txt = (await c.inner_text()).strip()
                    if not txt:
                        try:
                            txt = (await c.evaluate(
                                "el => { const id = el.id; const lbl = id ? document.querySelector(`label[for=\"${id}\"]`) : el.closest('label'); const v = (el.value && el.value !== 'on') ? el.value : ''; return (lbl && lbl.innerText) || v || ''; }"
                            ) or "").strip()
                        except Exception:
                            txt = ""
                    if txt and txt not in chip_texts and txt.lower() != "skip this question":
                        visible_chips.append((c, txt))
                        chip_texts.append(txt)

            # 1b. Check for Checkbox options + labels inside scope
            checkbox_els = await scope.query_selector_all("input[type='checkbox']")
            visible_checkboxes = []
            checkbox_choices = []
            for cb in checkbox_els:
                try:
                    if not await cb.is_visible() or await self._is_control_disabled(cb):
                        continue
                    lbl = ""
                    eval_cb = getattr(cb, "evaluate", None)
                    if callable(eval_cb):
                        try:
                            lbl = (await eval_cb(
                                """el => {
                                    if (el.id) {
                                        const f = document.querySelector(`label[for="${el.id}"]`);
                                        if (f && f.innerText) return f.innerText.trim();
                                    }
                                    const wrap = el.closest('label');
                                    if (wrap && wrap.innerText) return wrap.innerText.trim();
                                    return (el.parentElement && el.parentElement.innerText) ? el.parentElement.innerText.trim() : '';
                                }"""
                            )) or ""
                        except Exception:
                            lbl = ""
                    lbl = lbl.strip()
                    visible_checkboxes.append((cb, lbl))
                    if lbl and lbl not in checkbox_choices:
                        checkbox_choices.append(lbl)
                except Exception:
                    continue

            all_choices = chip_texts or checkbox_choices
            # Check if answer is known by Profile Repository
            details = self.profile_repo.get_answer_details(q_text, choices=all_choices, is_dubai=is_dubai)

            # If answer is unknown, record to pending questions queue and pause application
            if not details.get("is_known", True) and not (dry_run and step >= 2):
                logger.warning(
                    f"[MISSING ANSWER] Unknown question: '{q_text}' (Choices: {all_choices}). "
                    f"Pausing application and queuing for candidate input."
                )
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                proof = settings.SCREENSHOTS_DIR / f"naukri_missing_answers_{timestamp}.png"
                await page.screenshot(path=str(proof))

                try:
                    from src.automation.pending_questions_manager import PendingQuestionsManager
                    mgr = PendingQuestionsManager()
                    j_id = (job_info or {}).get("job_id") or str(abs(hash(q_text)))
                    mgr.add_pending_question(
                        job_id=j_id,
                        title=(job_info or {}).get("title", "GenAI Developer"),
                        company=(job_info or {}).get("company", "Target Employer"),
                        url=(job_info or {}).get("url", page.url),
                        location=(job_info or {}).get("location", ""),
                        question=q_text,
                        choices=all_choices,
                        proof_screenshot=str(proof),
                    )
                except Exception as e:
                    logger.warning(f"Could not record pending question: {e}")

                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "needs_user_answer",
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": submitted_in_drawer,
                    "message": f"Paused: Question '{q_text}' requires your answer. Prompted in Dashboard.",
                    "missing_question": q_text,
                    "choices": all_choices,
                    "proof_screenshot": str(proof),
                    "dry_run": dry_run,
                }

            step_answered = None
            if visible_chips:
                best_answer = details.get("answer") or self.profile_repo.get_answer(q_text, choices=chip_texts, is_dubai=is_dubai)
                logger.info(f"Available options: {chip_texts} -> Selected: '{best_answer}'")

                # Robust click with fuzzy/substring match (never match empty string)
                target_chip = None
                ans_low = best_answer.strip().lower()
                for chip, txt in visible_chips:
                    txt_low = txt.strip().lower()
                    if not txt_low or not ans_low:
                        continue
                    if txt_low == ans_low:
                        target_chip = chip
                        break
                    if ans_low in txt_low or txt_low in ans_low:
                        target_chip = chip

                if target_chip:
                    if self.supervised or vars(page).get("_naukri_expected"):
                        blocked = await self._supervised_guard(page, clicked=True)
                        if blocked:
                            return blocked
                    await target_chip.click()
                    # Verify underlying radio input became checked when present in real DOM
                    radio_ok = True
                    try:
                        radio_ok = bool(await target_chip.evaluate(
                            """el => {
                                const inp = el.matches("input[type='radio']") ? el : (el.querySelector("input[type='radio']") || (el.getAttribute('for') ? document.getElementById(el.getAttribute('for')) : null));
                                if (!inp) return true;
                                if (!inp.checked) {
                                    inp.click();
                                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                                    inp.dispatchEvent(new Event('change', { bubbles: true }));
                                }
                                return !!inp.checked;
                            }"""
                        ))
                    except Exception:
                        radio_ok = True
                    if not radio_ok:
                        logger.warning(f"Radio selection '{best_answer}' did not become checked for '{q_text}'.")
                        diag_shot = await self._capture_path2_diagnostic(
                            page, scope, reason="radio_selection_unconfirmed", timestamp=timestamp, step=step, q_text=q_text
                        )
                        return {
                            "path": "path_2_in_app_questionnaire",
                            "status": "uncertain" if submitted_in_drawer else "failed",
                            "uncertain": bool(submitted_in_drawer),
                            "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                            "clicked_apply": submitted_in_drawer,
                            "error_type": "path2_selection_failed",
                            "message": f"Selected option '{best_answer}' did not register as checked.",
                            "questions_answered": answered_questions,
                            "proof_screenshot": diag_shot,
                            "dry_run": dry_run,
                        }
                    step_answered = {"question": q_text, "answer": best_answer, "type": "choice"}
                else:
                    logger.warning(f"No enabled matching option for '{best_answer}' in {chip_texts} on '{q_text}'.")
                    diag_shot = await self._capture_path2_diagnostic(
                        page, scope, reason="no_matching_enabled_option", timestamp=timestamp, step=step, q_text=q_text
                    )
                    return {
                        "path": "path_2_in_app_questionnaire",
                        "status": "uncertain" if submitted_in_drawer else "failed",
                        "uncertain": bool(submitted_in_drawer),
                        "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                        "clicked_apply": submitted_in_drawer,
                        "error_type": "path2_selection_failed",
                        "message": f"No enabled option matched '{best_answer}' for '{q_text}'.",
                        "questions_answered": answered_questions,
                        "proof_screenshot": diag_shot,
                        "dry_run": dry_run,
                    }
                await asyncio.sleep(1)

            # 2. Check for Textarea, Text/Number Input, or Contenteditable inside scope
            text_input = await scope.query_selector(
                "input[type='text']:visible, input:not([type]):visible, textarea:visible, "
                "input[type='number']:visible, input[class*='input']:visible, "
                "div[contenteditable='true']:visible, [role='textbox']:visible"
            )
            if text_input and not visible_chips and not visible_checkboxes:
                answer = details.get("answer") or self.profile_repo.get_answer(q_text, is_dubai=is_dubai)
                logger.info(f"Formulating text answer for '{q_text}': '{answer}'")
                filled_ok = False
                try:
                    await text_input.fill(answer)
                    filled_ok = True
                except Exception:
                    try:
                        await text_input.click(force=True)
                        await page.keyboard.type(answer)
                        filled_ok = True
                    except Exception:
                        filled_ok = False
                try:
                    await text_input.dispatch_event("input")
                    await text_input.dispatch_event("change")
                except Exception:
                    pass
                if filled_ok:
                    step_answered = {"question": q_text, "answer": answer, "type": "text"}
                await asyncio.sleep(0.5)

            # 3. Check for Checkboxes matching truthful saved answer (or consent box when no options)
            if visible_checkboxes:
                if checkbox_choices:
                    best_cb_answer = str(details.get("answer") or "").strip().lower()
                    selected_cbs = []
                    for cb, lbl in visible_checkboxes:
                        lbl_l = lbl.lower()
                        if best_cb_answer and (lbl_l == best_cb_answer or lbl_l in best_cb_answer or best_cb_answer in lbl_l):
                            if not await cb.is_checked():
                                await cb.check()
                            if await cb.is_checked():
                                selected_cbs.append(lbl)
                    if selected_cbs:
                        step_answered = {"question": q_text, "answer": ", ".join(selected_cbs), "type": "checkbox"}
                else:
                    for cb, _ in visible_checkboxes:
                        if not await cb.is_checked():
                            await cb.check()
                            logger.info("Checked required questionnaire confirmation box.")

            # Click actionable Next / Submit / Send / Save control (never broad div:has-text('Save') or disabled/generic wrappers)
            next_btn = None
            save_selectors = (
                ".sendMsgbtn_container button",
                "div.sendMsg",
                "button:has-text('Save & Next')",
                "button:has-text('Save')",
                "button:has-text('Next')",
                "button:has-text('Submit')",
                "button:has-text('Send')",
                "span.send-btn",
                "button[type='submit']",
                ".quick-reply-btn",
            )
            for ssel in save_selectors:
                try:
                    cand_btn = await scope.query_selector(ssel)
                    if cand_btn and await cand_btn.is_visible():
                        if await self._is_control_disabled(cand_btn):
                            continue
                        next_btn = cand_btn
                        break
                except Exception:
                    continue

            if next_btn:
                submitted_in_drawer = True
                if job_info is not None:
                    job_info["submission_action_at"] = datetime.now(timezone.utc).isoformat()
                if step_answered and (not answered_questions or answered_questions[-1]["question"] != step_answered["question"]):
                    answered_questions.append(step_answered)
                if self.supervised or vars(page).get("_naukri_expected"):
                    blocked = await self._supervised_guard(page, clicked=True)
                    if blocked:
                        return blocked
                await next_btn.click()
                await asyncio.sleep(1.5)
            elif text_input and not visible_chips:
                submitted_in_drawer = True
                if job_info is not None:
                    job_info["submission_action_at"] = datetime.now(timezone.utc).isoformat()
                if step_answered and (not answered_questions or answered_questions[-1]["question"] != step_answered["question"]):
                    answered_questions.append(step_answered)
                if self.supervised or vars(page).get("_naukri_expected"):
                    blocked = await self._supervised_guard(page, clicked=True)
                    if blocked:
                        return blocked
                await page.keyboard.press("Enter")
                await asyncio.sleep(1)
            else:
                logger.warning(f"No enabled Save/Submit control found in questionnaire drawer on step {step + 1}; stopping.")
                diag_shot = await self._capture_path2_diagnostic(
                    page, scope, reason="no_enabled_save_control", timestamp=timestamp, step=step, q_text=q_text
                )
                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "uncertain" if submitted_in_drawer else "failed",
                    "uncertain": bool(submitted_in_drawer),
                    "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                    "clicked_apply": submitted_in_drawer,
                    "message": "No enabled Save/Submit control found in questionnaire drawer.",
                    "questions_answered": answered_questions,
                    "proof_screenshot": diag_shot,
                    "dry_run": dry_run,
                }

        if not dry_run and not await self._check_easy_apply_success(page, job_info=job_info):
            return {
                "path": "path_2_in_app_questionnaire",
                "status": "uncertain",
                "uncertain": True,
                "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED if submitted_in_drawer else ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": submitted_in_drawer,
                "message": (
                    f"Completed {len(answered_questions)} screening questions, "
                    "but portal submission confirmation could not be verified."
                ),
                "questions_answered": answered_questions,
                "proof_screenshot": None,
                "dry_run": dry_run,
            }

        return {
            "path": "path_2_in_app_questionnaire",
            "status": "applied",
            "attempt_state": ATTEMPT_CONFIRMED,
            "clicked_apply": submitted_in_drawer,
            "message": f"Successfully completed {len(answered_questions)} screening questions using Profile Repository.",
            "questions_answered": answered_questions,
            "proof_screenshot": None,
            "dry_run": dry_run,
        }

    async def _is_control_disabled(self, el) -> bool:
        """Return True when a native or custom-div control (or its ancestor) is disabled."""
        try:
            is_dis = getattr(el, "is_disabled", None)
            if callable(is_dis) and await is_dis():
                return True
        except Exception:
            pass
        try:
            eval_fn = getattr(el, "evaluate", None)
            if callable(eval_fn):
                res = await eval_fn(
                    """e => !!(
                        e.disabled ||
                        e.getAttribute('aria-disabled') === 'true' ||
                        /(?:^|\\s|[_-])disabled(?:$|\\s|[_-])/i.test(String(e.className || '')) ||
                        e.closest('[disabled], [aria-disabled="true"], .disabled')
                    )"""
                )
                return res is True
        except Exception:
            pass
        return False

    async def _capture_path2_diagnostic(
        self, page: Page, scope, *, reason: str, timestamp: str, step: int, q_text: str
    ) -> Optional[str]:
        """Capture private screenshot and sanitized scoped drawer metadata on Path 2 stall/failure."""
        shot_path: Optional[str] = None
        try:
            settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            shot = settings.SCREENSHOTS_DIR / f"naukri_path2_diag_{timestamp}_s{step + 1}.png"
            await page.screenshot(path=str(shot))
            shot_path = str(shot)
        except Exception:
            shot_path = None
        try:
            eval_fn = getattr(scope, "evaluate", None)
            summary = []
            if callable(eval_fn):
                summary = await eval_fn(
                    """sc => {
                        const root = (sc && typeof sc.querySelectorAll === 'function') ? sc : document;
                        return Array.from(root.querySelectorAll('button, input, label, div.sendMsg, [role="button"]'))
                            .slice(0, 12)
                            .map(e => ({
                                tag: e.tagName.toLowerCase(),
                                type: e.getAttribute('type') || '',
                                cls: String(e.className || '').slice(0, 48),
                                ariaDisabled: e.getAttribute('aria-disabled') || '',
                                disabled: !!e.disabled,
                                checked: !!e.checked,
                                text: (e.innerText || '').trim().slice(0, 40)
                            }));
                    }"""
                )
            logger.info(f"[NAUKRI-DIAG] Path2 {reason} step={step + 1} prompt={q_text[:80]!r} controls={summary}")
        except Exception:
            pass
        return shot_path

    @staticmethod
    def _is_typing_dots_text(txt: str) -> bool:
        cleaned = (txt or "").strip()
        return bool(cleaned) and bool(re.fullmatch(r"[\u2022\u00b7.\u2026\s]{2,16}", cleaned))

    @classmethod
    def _is_non_question_intro_text(cls, txt: str) -> bool:
        """Return True for welcome/profile-update intro banners, preserving genuine profile questions."""
        cleaned = " ".join((txt or "").strip().split())
        if not cleaned or cls._is_typing_dots_text(cleaned):
            return True
        if "?" in cleaned:
            return False
        low = cleaned.lower()
        question_cues = (
            "how many", "how much", "what is", "what's", "which ", "when ", "where ",
            "are you", "do you", "have you", "can you", "will you", "would you",
            "years of", "total experience", "notice period", "expected ctc", "current ctc", "salary",
            "relocate", "residing", "enter ", "select ", "choose ", "specify ",
        )
        if any(cue in low for cue in question_cues):
            return False
        intro_phrases = (
            "we request you to take",
            "couple of minutes to update your profile",
            "this helps us to recommend better jobs",
            "updated profile receives higher recruiter actions",
            "please answer a few questions",
            "please answer the following questions",
            "thank you for showing interest",
            "thank you for applying",
        )
        if any(p in low for p in intro_phrases):
            return True
        if re.match(r"^(hi|hello|hey)\b", low) and len(low) <= 120:
            return True
        return False

    async def _has_profile_update_intro_banner(self, scope) -> bool:
        """Return True if scope contains a visible post-apply profile-update intro banner."""
        try:
            eval_fn = getattr(scope, "evaluate", None)
            if not callable(eval_fn):
                return False
            res = await eval_fn(
                """sc => {
                    const root = (sc && typeof sc.querySelectorAll === 'function') ? sc : document;
                    for (const el of root.querySelectorAll(".botMsg, div[class*='botMsg'], .bot-msg, .msg")) {
                        const t = (el.innerText || '').toLowerCase();
                        if (t.includes('couple of minutes to update your profile') || t.includes('recommend better jobs') || t.includes('higher recruiter actions')) {
                            return true;
                        }
                    }
                    return false;
                }"""
            )
            return res is True
        except Exception:
            return False

    async def _verify_post_apply_with_trusted_evidence(
        self, page: Page, *, job_info: Optional[Dict[str, Any]], timestamp: str
    ) -> Tuple[bool, Optional[str], str]:
        """Verify if the target job was already submitted using strict same-account, exact-job evidence."""
        info = job_info if isinstance(job_info, dict) else {}
        pre_ok = bool(info.get("pre_apply_verified"))
        if await self._check_easy_apply_success(page, allow_applied_button=pre_ok, job_info=info):
            return True, None, "easy_apply_dom"
        if pre_ok and info.get("submission_action_at"):
            return await self._verify_submission_fallback(
                page, job_info=info, timestamp=timestamp, pre_apply_verified=True
            )
        return False, None, "unconfirmed"

    async def _has_visible_typing_indicator(self, scope) -> bool:
        """Return True if a chatbot typing animation or dot-bubble is visible in scope."""
        try:
            res = await scope.evaluate(
                """sc => {
                    const root = (sc && typeof sc.querySelectorAll === 'function') ? sc : document;
                    const sels = ".botTyping, [class*='botTyping'], [class*='typing-indicator'], [class*='typingIndicator'], [class*='typingDots'], [class*='typing-dots'], [aria-label*='typing' i], [data-testid*='typing' i]";
                    for (const el of root.querySelectorAll(sels)) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none') {
                            return true;
                        }
                    }
                    for (const el of root.querySelectorAll(".botMsg, div[class*='botMsg'], .bot-msg, .msg")) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        const t = (el.innerText || '').trim();
                        if (t && /^[•·.\\u2026\\s]{2,16}$/.test(t)) return true;
                    }
                    return false;
                }"""
            )
            return res is True
        except Exception as exc:
            if self._is_context_loss_error(exc):
                raise
            return False

    async def _has_actionable_question_controls(self, scope) -> bool:
        """Return True if scope contains at least one visible input/selection control."""
        sels = (
            "input:not([type='hidden']), textarea, select, [role='radio'], [role='checkbox'], "
            "[role='textbox'], [contenteditable='true'], .options-wrap button, .quick-reply-btn, "
            "label.ssrc__label, label.radio-label"
        )
        try:
            eval_fn = getattr(scope, "evaluate", None)
            if callable(eval_fn):
                res = await eval_fn(
                    """(sc, sels) => {
                        const root = (sc && typeof sc.querySelectorAll === 'function') ? sc : document;
                        for (const el of root.querySelectorAll(sels)) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none') {
                                return true;
                            }
                        }
                        return false;
                    }""",
                    sels,
                )
                if res is True:
                    return True
                if res is False:
                    return False
        except Exception as exc:
            if self._is_context_loss_error(exc):
                raise
        # Fallback for lightweight mock scopes without DOM getBoundingClientRect
        try:
            for sel in (
                "input", "textarea", "select", "input[type='checkbox']", "input[type='radio']",
                "[contenteditable='true']", "label.ssrc__label", "label.radio-label",
                ".options-wrap button", ".quick-reply-btn", ".chip",
            ):
                for el in await scope.query_selector_all(sel):
                    if await el.is_visible():
                        return True
            q_one = getattr(scope, "query_selector", None)
            if callable(q_one):
                for sel in ("input", "textarea", "select", "[contenteditable='true']"):
                    if await q_one(sel) is not None:
                        return True
        except Exception as exc:
            if self._is_context_loss_error(exc):
                raise
        return False

    async def _wait_for_questionnaire_step_ready(
        self,
        page: Page,
        *,
        step: int,
        saw_drawer_initially: bool,
        job_info: Optional[Dict[str, Any]] = None,
        timeout_s: float = 8.0,
        poll_s: float = 0.15,
    ) -> Tuple[str, Any, str]:
        """Wait boundedly for typing indicators to settle and a stable actionable question + controls to appear."""
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        stable_prompt: Optional[str] = None
        last_typing = False
        last_q = ""
        last_controls = False
        last_drawer = None

        while True:
            if is_shutting_down():
                return "shutdown", None, ""
            try:
                modal_container = await self._resolve_active_drawer(page)
                last_drawer = modal_container
                if step > 0 and saw_drawer_initially and modal_container is None:
                    return "drawer_gone", None, ""
                scope = modal_container or page
                last_typing = await self._has_visible_typing_indicator(scope)
                last_q = await self._get_current_question_text(scope)
                last_controls = await self._has_actionable_question_controls(scope)
            except Exception as exc:
                if self._is_context_loss_error(exc):
                    return "context_lost", None, ""
                raise

            if (not last_typing) and bool(last_q) and last_controls:
                if stable_prompt == last_q:
                    return "ready", modal_container, last_q
                stable_prompt = last_q
            else:
                stable_prompt = None

            if time.monotonic() >= deadline:
                if last_typing:
                    return "timeout_typing", last_drawer, last_q
                if not last_q:
                    return "timeout_intro_only", last_drawer, ""
                return "timeout_no_controls", last_drawer, last_q
            await asyncio.sleep(poll_s)

    async def _get_current_question_text(self, scope) -> str:
        """Extract the text of the latest genuine question asked by the Naukri chatbot/modal."""
        selectors = [
            ".botMsg.msg span",
            ".botMsg.msg",
            "div[class*='botMsg'] span",
            "div[class*='botMsg']",
            ".bot-msg:last-child .msgContent",
            ".bot-msg:last-child",
            ".chat-question",
            ".question-title",
            ".quesText",
            ".bot-question-text",
            "div[class*='bot-'] p",
            "div[class*='botMessage']",
            ".msg-text",
            ".bot-question",
            "div[class*='question']",
            ".ques-title",
            "form .title",
        ]
        for sel in selectors:
            try:
                elements = await scope.query_selector_all(sel)
                for el in reversed(elements):
                    if await el.is_visible():
                        txt = (await el.inner_text()).strip()
                        if (
                            txt
                            and len(txt) > 3
                            and not any(txt.lower().startswith(x) for x in ["posted:", "openings:", "applicants:", "apply", "save"])
                            and not self._is_non_question_intro_text(txt)
                        ):
                            return txt
            except Exception as exc:
                if self._is_context_loss_error(exc):
                    return ""
                pass

        # Fallback to general label only if not an option label
        try:
            labels = await scope.query_selector_all("label:not(.radio-label):not(.checkbox-label):not(.ssrc__label)")
            for el in reversed(labels):
                if await el.is_visible():
                    txt = (await el.inner_text()).strip()
                    if (
                        txt
                        and len(txt) > 5
                        and not any(txt.lower().startswith(x) for x in ["posted:", "openings:", "applicants:", "apply", "save", "skip"])
                        and not self._is_non_question_intro_text(txt)
                    ):
                        return txt
        except Exception as exc:
            if self._is_context_loss_error(exc):
                return ""
            pass

        return ""

    # =========================================================================
    # PATH 3: EXTERNAL COMPANY SITE / ATS REDIRECTION & AUTO-LOGIN
    # =========================================================================
    async def _is_external_apply_button(self, page: Page) -> bool:
        """Check if apply button explicitly states redirection to external site."""
        external_selectors = [
            "button:has-text('Apply on company site')",
            "a:has-text('Apply on company site')",
            "button:has-text('Apply on website')",
            "a:has-text('Apply on website')",
            "a[href*='company-site']",
        ]
        for sel in external_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                pass
        return False

    async def _wait_for_popup(self, context: BrowserContext, timeout: float = 5.0) -> Optional[Page]:
        """Wait for an external window popup with timeout."""
        try:
            return await context.wait_for_event("page", timeout=int(timeout * 1000))
        except Exception:
            return None

    async def _execute_path_3_external(
        self,
        context: BrowserContext,
        page: Page,
        is_dubai: bool,
        dry_run: bool,
        timestamp: str,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute Path 3: External site redirection, auto-login/register, and ATS form autofill."""
        logger.info("Executing Path 3: External Company Site / ATS Portal Redirection...")
        await page.wait_for_load_state("domcontentloaded")
        await asyncio.sleep(4)

        external_url = page.url
        logger.info(f"Target External Portal URL: {external_url}")

        credentials = self.profile.get("credentials", {})
        login_email = credentials.get("standard_email") or ""
        login_password = credentials.get("standard_password") or ""

        # 1. Attempt Auto-Login or Registration on External Site
        auth_action_taken = await self._handle_external_auth(page, login_email, login_password)
        logger.info(f"External Portal Auth Result: {auth_action_taken}")

        # 2. Upload Tailored PDF Resume
        pdf_path = ProfileRepository.get_persistent_resume_path() or self.profile_repo.get_resume_path()
        logger.info(f"Using Candidate Resume: {pdf_path.name}")

        # 3. Handle External ATS: Workday or Adaptive External Apply Engine
        lower_url = external_url.lower()
        is_workday = "myworkdayjobs.com" in lower_url or "workday" in lower_url or bool(await page.query_selector("[data-automation-id]"))

        fill_rep = {}
        if is_workday:
            logger.info("Engaging Workday Engine for external portal...")
            ats_type = "workday"
            workday = WorkdayAutoApplyEngine(page, self.profile)
            await workday.upload_resume(pdf_path)
            await workday.fill_candidate_info(is_dubai=is_dubai)
            await workday.handle_regional_questionnaire(is_dubai=is_dubai)
            # Detect if Workday is blocked on a Sign-In modal before assuming success
            has_workday_login = bool(
                await page.query_selector(
                    "input[type='password']:visible, [data-automation-id='signInSubmitButton']:visible"
                )
            )
            if has_workday_login:
                status = "failed"
                message = "Workday portal requires account Sign In (not submitted)."
            elif dry_run:
                status = "applied"
                message = f"Autofilled Workday portal in dry-run mode ({login_email})."
            else:
                # Only mark applied in live mode if a Workday Submit button is actually reached
                status = "failed"
                message = "Workday Submit button not reached (not submitted)."
        else:
            logger.info(f"Engaging Adaptive External Apply Engine on: {external_url[:60]}...")
            adaptive_engine = AdaptiveExternalApplyEngine(page, self.profile)
            fill_rep = await adaptive_engine.apply_adaptively(
                pdf_path=pdf_path,
                is_dubai=is_dubai,
                dry_run=dry_run,
                max_steps=5,
                job_info=job_info,
            )
            ats_type = fill_rep.get("portal_type", "universal_custom")
            status = fill_rep.get("status", "applied")
            message = fill_rep.get("message") or f"Autofilled {ats_type.upper()} portal form adaptively ({login_email})."

            # Register any unknown questions with Action Center
            for uq in fill_rep.get("unknown_questions", []):
                prompt = uq.get("prompt")
                if prompt:
                    self.pending_mgr.add_pending_question(
                        job_id=job_info.get("job_id", f"ext_{timestamp}") if job_info else f"ext_{timestamp}",
                        title=job_info.get("title", "External Career Role") if job_info else "External Career Role",
                        company=job_info.get("company", "Company Career Portal") if job_info else "Company Career Portal",
                        url=external_url,
                        location=self.profile.get("personal", {}).get("current_location", ""),
                        question=prompt,
                        proof_screenshot=None,
                    )

        # 4. ALWAYS capture screenshot for Path 3 (user needs to manually verify submission)
        proof = fill_rep.get("proof_screenshot")
        settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        proof_file = settings.SCREENSHOTS_DIR / f"naukri_path3_verification_{timestamp}.png"
        try:
            await page.screenshot(path=str(proof_file), full_page=True)
            proof = str(proof_file)
            logger.info(f"[PATH3] Verification screenshot saved: {proof_file.name}")
        except Exception as e:
            logger.warning(f"[PATH3] Screenshot capture failed: {e}")
        # Log extra warning if form had errors
        has_errors = bool(fill_rep.get("errors")) or status in ("error", "failed")
        if has_errors:
            logger.warning(f"[PATH3] Form errors detected: {fill_rep.get('errors', status)}")
            if fill_rep.get("status") == "failed":
                status = "failed"

        from src.automation.submission_state import (
            ATTEMPT_CONFIRMED,
            ATTEMPT_PRE_SUBMISSION,
            ATTEMPT_SUBMITTED_UNCONFIRMED,
            classify_attempt_state,
        )

        # 5. Workday Final Submit handling if Workday
        workday_uncertain = False
        verify_res: Dict[str, Any] = {}
        if is_workday and not dry_run and status != "failed":
            from src.automation.ats_engine import strict_post_submit_verify

            submit_btn = await page.query_selector(
                "[data-automation-id='bottom-navigation-submit-button'], button:has-text('Submit Application')"
            )
            verify_res = await strict_post_submit_verify(page, submit_btn, "workday", dry_run)
            status = verify_res.get("status", "failed")
            message = verify_res.get("message", message)
            workday_uncertain = bool(verify_res.get("uncertain"))
            if workday_uncertain:
                status = "uncertain"

        sub_state = verify_res if verify_res else fill_rep
        if is_workday and status == "failed" and not verify_res:
            explicit_attempt_state = ATTEMPT_PRE_SUBMISSION
            sub_clicked = False
        elif is_workday and dry_run and status == "applied":
            status = "dry_run_verified"
            explicit_attempt_state = ATTEMPT_PRE_SUBMISSION
            sub_clicked = False
        else:
            explicit_attempt_state = classify_attempt_state(sub_state)
            sub_clicked = bool(sub_state.get("clicked_apply", False))

        out = {
            "path": "path_3_external_ats",
            "ats_type": ats_type,
            "external_url": external_url,
            "auth_status": auth_action_taken,
            "status": status,
            "message": message,
            "proof_screenshot": proof,
            "dry_run": dry_run,
            "attempt_state": explicit_attempt_state,
            "clicked_apply": sub_clicked,
        }
        if workday_uncertain or fill_rep.get("uncertain") or fill_rep.get("status") == "uncertain":
            out["uncertain"] = True
        return out

    async def _handle_external_auth(self, page: Page, email: str, password: str) -> str:
        """Detect and perform external account login or registration."""
        try:
            # Check for standard sign in triggers
            sign_in_link = await page.query_selector(
                "a:has-text('Sign In'), button:has-text('Sign In'), a:has-text('Log In'), "
                "button:has-text('Log In'), [data-automation-id='signInLink']"
            )
            if sign_in_link and await sign_in_link.is_visible():
                logger.info("Found Sign In trigger on external site. Clicking...")
                await sign_in_link.click()
                await asyncio.sleep(2)

            # Check for Email & Password input fields
            email_input = await page.query_selector(
                "input[type='email'], input[name*='email'], input[id*='email'], "
                "input[data-automation-id='email'], input[placeholder*='Email']"
            )
            pass_input = await page.query_selector(
                "input[type='password'], input[name*='password'], input[id*='password'], "
                "input[data-automation-id='password'], input[placeholder*='Password']"
            )

            if email_input and pass_input and await email_input.is_visible():
                logger.info(f"Injecting standard candidate credentials ({email})...")
                await email_input.fill(email)
                await pass_input.fill(password)
                await asyncio.sleep(0.5)

                # Check for confirm password field (Registration case)
                confirm_pass = await page.query_selector(
                    "input[name*='confirm'], input[id*='confirm'], input[placeholder*='Confirm Password']"
                )
                if confirm_pass and await confirm_pass.is_visible():
                    logger.info("Registration detected: filling confirm password...")
                    await confirm_pass.fill(password)

                # Check consent checkbox
                checkbox = await page.query_selector("input[type='checkbox']")
                if checkbox and not await checkbox.is_checked():
                    await checkbox.check()

                # Click Submit / Sign In
                submit_auth = await page.query_selector(
                    "button[type='submit'], button:has-text('Sign In'), button:has-text('Log In'), "
                    "button:has-text('Create Account'), [data-automation-id='signInSubmitButton']"
                )
                if submit_auth and await submit_auth.is_visible():
                    await submit_auth.click()
                    logger.info("Submitted external portal authentication form.")
                    await asyncio.sleep(3)
                    return "authenticated_via_credentials"

                return "credentials_injected"

            return "no_login_required"

        except Exception as e:
            logger.warning(f"External authentication attempt encountered error: {e}")
            return f"auth_exception_{e}"


if __name__ == "__main__":
    import argparse
    from rich.console import Console
    from rich.panel import Panel

    parser = argparse.ArgumentParser(description="Naukri 3-Path Autonomous Auto-Apply Engine")
    parser.add_argument("--url", type=str, required=True, help="Naukri job application URL")
    parser.add_argument("--location", type=str, default="Pune, India", choices=["Pune, India", "Dubai, UAE"])
    parser.add_argument("--submit", action="store_true", help="Live submit application (default is safe dry-run)")
    parser.add_argument("--interactive", action="store_true", help="Run headed Edge browser to inspect visually")

    args = parser.parse_args()
    console = Console()

    engine = NaukriAutoApplyEngine(
        headless=False if args.interactive else None,
        dry_run=not args.submit,
    )

    res = asyncio.run(engine.apply_to_job(
        job_url=args.url,
        location=args.location,
        dry_run=not args.submit,
    ))

    console.print(Panel(
        f"[bold green]Job URL:[/bold green] {res.get('job_url')}\n"
        f"[bold green]Path Executed:[/bold green] {res.get('path')}\n"
        f"[bold green]Status:[/bold green] {res.get('status')}\n"
        f"[bold green]Message:[/bold green] {res.get('message')}\n"
        f"[bold green]Proof Screenshot:[/bold green] {res.get('proof_screenshot', 'N/A')}",
        title="🤖 Naukri Auto-Apply Result",
        border_style="cyan"
    ))
