from src.core.search_preferences import (
    apply_naukri_search_filters,
    keywords as user_keywords,
    pairs as search_pairs,
    naukri_urls,
)
from src.core.user_context import UserPath, user_id as get_user_id
import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from playwright.async_api import Page

from config.settings import load_user_settings, settings
from src.core.db.store import (
    compute_discovery_priority,
    enqueue_job,
    enqueue_jobs_bulk,
    expire_stale_queued_jobs,
    list_queue_items,
    load_discovery_state,
    load_portal_quota_state,
    mark_portal_quota_notified,
    mark_queue_items_status,
    requeue_deferred_jobs,
    save_discovery_state,
)
from src.core.logger import logger
from src.core.locks import is_shutting_down
from src.core.profile_repository import ProfileRepository
from src.automation.browser_factory import BrowserFactory
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine


class NaukriJobScraper:
    """Autonomous Naukri Scraper and Auto-Apply Pipeline

    Scrapes live Naukri job listings within a configurable 30-day timeframe for target
    roles across configured geographies, deduplicates against the SQLite ledger,
    persists backlog items, and auto-applies autonomously.
    """

    APPLIED_LEDGER_PATH = UserPath("DATA_DIR", "applied_jobs.json")

    DEFAULT_QUERIES = []

    def __init__(self, headless: Optional[bool] = None):
        self.headless = settings.HEADLESS if headless is None else headless
        self._ensure_ledger_file()

    def _ensure_ledger_file(self) -> None:
        """Initialize applied_jobs.json ledger atomically if it doesn't exist."""
        from src.core.json_store import get_path_lock, write_json_atomic
        with get_path_lock(self.APPLIED_LEDGER_PATH):
            if not self.APPLIED_LEDGER_PATH.exists():
                write_json_atomic(self.APPLIED_LEDGER_PATH, {}, indent=2)

    def load_applied_ledger(self) -> Dict[str, Dict[str, Any]]:
        """Load history of applied jobs from Phase 2 SQLite store (auto-migrating JSON on first read)."""
        from src.core.db.store import load_applications
        from src.core.user_context import user_id
        return load_applications(user_id())

    def save_applied_ledger(self, ledger: Dict[str, Dict[str, Any]]) -> None:
        """Persist applied jobs history to SQLite and atomic JSON mirror."""
        from src.core.db.store import upsert_application
        from src.core.json_store import write_json_atomic
        from src.core.user_context import user_id
        uid = user_id()
        for jid, entry in (ledger or {}).items():
            if isinstance(entry, dict):
                upsert_application(uid, str(jid), entry, portal=entry.get("source") or "naukri")
        write_json_atomic(self.APPLIED_LEDGER_PATH, ledger, indent=2)

    def _record_ledger_entry(self, job_id: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Transactionally record a single job entry in SQLite and export non-authoritative JSON mirror."""
        from src.core.db.store import upsert_application
        from src.core.user_context import user_id

        uid = user_id()
        upsert_application(uid, job_id, entry, portal=entry.get("source") or "naukri")
        return self._mirror_recorded_entry(job_id, entry)

    def _mirror_recorded_entry(self, job_id: str, entry: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Live lease completion already committed the authoritative SQLite result."""
        from src.automation.apply_cycle_helper import mirror_ledger_entry_best_effort
        from src.core.db.store import load_applications

        ledger = load_applications(get_user_id())
        mirror_ledger_entry_best_effort(self.APPLIED_LEDGER_PATH, job_id, ledger.get(job_id, entry))
        return ledger

    def _supervised_integrity(self) -> bool:
        """Fail closed if the account mirror is unreadable or differs from SQLite."""
        from src.core.db.engine import get_session
        from src.core.json_store import get_path_lock
        from sqlalchemy import text
        import json

        try:
            with get_session() as session:
                if session.get_bind().dialect.name == "sqlite":
                    if session.scalar(text("PRAGMA quick_check")) != "ok" or session.execute(text("PRAGMA foreign_key_check")).first():
                        return False
            with get_path_lock(self.APPLIED_LEDGER_PATH):
                mirror = json.loads(self.APPLIED_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            records = self.load_applied_ledger()
            return records.keys() == mirror.keys() and all(
                row.get("status") == mirror[jid].get("status")
                and bool(row.get("uncertain")) == bool(mirror[jid].get("uncertain"))
                and bool(row.get("dry_run", True)) == bool(mirror[jid].get("dry_run", True))
                for jid, row in records.items()
            )
        except Exception:
            return False

    @staticmethod
    def check_session_health(state_file: Optional[Path] = None) -> Dict[str, Any]:
        from src.automation.naukri_session import NaukriSession
        info = NaukriSession(state_file or settings.SESSIONS_DIR / "naukri_state.json").status()
        return {"healthy": info["authenticated"], "reason": info["status"], "message": info["message"]}

    @staticmethod
    def parse_job_age_days_with_meta(date_str: str) -> Tuple[int, bool]:
        """Convert Naukri relative posting date string to (age_days, date_unknown).

        Empty or unrecognized strings are flagged with date_unknown=True so they can
        still be queued at lower priority without masquerading as confirmed 0d fresh jobs.
        """
        s = (date_str or "").lower().strip()
        if not s:
            return 0, True
        if any(w in s for w in ["just now", "today", "few hours", "hour", "mins ago", "min ago", "seconds ago"]):
            return 0, False
        if "yesterday" in s:
            return 1, False
        if "week" in s:
            nums = re.findall(r"\d+", s)
            weeks = int(nums[0]) if nums else 1
            return weeks * 7, False
        if "month" in s:
            nums = re.findall(r"\d+", s)
            months = int(nums[0]) if nums else 1
            return min(months * 30, 30) if months == 1 else months * 30, False
        if "30+" in s:
            return 30, False
        nums = re.findall(r"\d+", s)
        if nums:
            return int(nums[0]), False
        return 0, True

    @classmethod
    def parse_job_age_days(cls, date_str: str) -> int:
        """Convert Naukri relative posting date string to integer days."""
        age_days, _ = cls.parse_job_age_days_with_meta(date_str)
        return age_days

    @staticmethod
    async def _detect_page_block(page: Page) -> Optional[str]:
        """Detect login walls, CAPTCHAs, or HTTP 429 rate-limiting on a loaded Naukri page."""
        try:
            url_lower = (page.url or "").lower()
            if any(tok in url_lower for tok in ("nlogin", "/login", "captcha", "access-denied")):
                return "login_wall_or_captcha"
            body_text = ((await page.inner_text("body")) or "")[:2500].lower()
            if any(tok in body_text for tok in ("verify you are human", "captcha", "unusual traffic", "access denied")):
                return "captcha_or_access_block"
            if any(tok in body_text for tok in ("too many requests", "http 429", "rate limit")):
                return "rate_limited"
        except Exception:
            pass
        return None

    @staticmethod
    def extract_job_id(url: str) -> str:
        """Extract unique numerical identifier from Naukri URL."""
        nums = re.findall(r"\d{10,}", url)
        if nums:
            return nums[-1]
        # Fallback to slug hash
        return str(abs(hash(url)))

    @staticmethod
    def _build_paginated_url(feed_url: str, page_num: int) -> str:
        """Append Naukri's page suffix (e.g. '-2') before any query parameters."""
        if page_num <= 1:
            return feed_url
        if "?" in feed_url:
            base, query = feed_url.split("?", 1)
            return f"{base.rstrip('/')}-{page_num}?{query}"
        return f"{feed_url.rstrip('/')}-{page_num}"

    @staticmethod
    def _is_job_relevant(
        loc_text: str,
        exp_text: str,
        profile: Dict[str, Any],
        target_location: str = "",
        strict_experience: bool = True,
    ) -> tuple[bool, str]:
        """Filter out jobs whose minimum experience or onsite location conflicts with the candidate profile."""
        # 1. Experience check: skip roles requiring >2 years more than candidate's experience
        exp_cfg = profile.get("experience", {}) or {}
        personal_cfg = profile.get("personal", {}) or {}
        raw_years = None
        for cand_val in (
            exp_cfg.get("total_years"),
            personal_cfg.get("years_of_experience"),
            personal_cfg.get("experience_years"),
            personal_cfg.get("total_experience"),
        ):
            if cand_val is not None and str(cand_val).strip() != "":
                raw_years = cand_val
                break
        if raw_years is not None:
            try:
                cand_years = float(str(raw_years).strip().split()[0])
                m = re.search(r"(\d+)\s*[-–to]+\s*\d+", exp_text or "") or re.search(r"(\d+)\s*\+?\s*yr", (exp_text or "").lower())
                if m:
                    min_req = int(m.group(1))
                    max_allowed = cand_years if strict_experience else (cand_years + 2)
                    if min_req > max_allowed:
                        return False, f"Requires {min_req}+ yrs (profile: {cand_years:g} yrs)"
            except (ValueError, TypeError):
                pass

        # 2. Location check: explicit workflow target_location overrides profile target_locations
        explicit_locs = [l.strip().lower() for l in (target_location or "").split(",") if l.strip()]
        target_locs = explicit_locs or [
            l.strip().lower()
            for l in (profile.get("preferences", {}) or {}).get("target_locations", [])
            if l.strip()
        ]
        if target_locs and loc_text:
            city_aliases = {
                "bangalore": ("bangalore", "bengaluru"),
                "bengaluru": ("bangalore", "bengaluru"),
                "gurgaon": ("gurgaon", "gurugram"),
                "gurugram": ("gurgaon", "gurugram"),
                "mumbai": ("mumbai", "navi mumbai", "thane", "bombay"),
                "delhi": ("delhi", "new delhi", "ncr", "delhi/ncr"),
                "ncr": ("delhi", "new delhi", "ncr", "noida", "gurgaon", "gurugram"),
            }
            expanded_targets = set(target_locs)
            for t in target_locs:
                expanded_targets.update(city_aliases.get(t, (t,)))
            loc_lower = loc_text.lower()
            pref_locs = [
                l.strip().lower()
                for l in (profile.get("preferences", {}) or {}).get("target_locations", [])
                if l.strip()
            ]
            remote_allowed = any(t in ("remote", "work from home", "wfh") for t in (pref_locs + explicit_locs))
            # Hybrid roles remain tied to their listed city; only true remote/pan-India roles bypass city matching when allowed.
            is_remote_role = any(tok in loc_lower for tok in ("remote", "work from home", "wfh", "pan india", "anywhere"))
            if not (remote_allowed and is_remote_role):
                if not any(t in loc_lower for t in expanded_targets):
                    return False, f"Location '{loc_text}' outside target locations"

        return True, ""

    async def scrape_recent_jobs(
        self,
        search_urls: Optional[List[str]] = None,
        max_age_days: int = 30,
        max_results: int = 1000,
        excluded_companies: Optional[List[str]] = None,
        max_pages: int = 50,
        start_feed_index: int = 0,
        sort_by_date: bool = True,
        saved_feed_pages: Optional[Dict[str, int]] = None,
        supervised: bool = False,
        target_location: str = "",
    ) -> List[Dict[str, Any]]:
        """Discover Naukri job cards across feeds using fair round-robin and adaptive pagination."""
        health = self.check_session_health()
        self.last_session_health = health
        if not health.get("healthy"):
            logger.warning(f"[NAUKRI-AUTH] {health.get('message')}")
            self.last_discovery_stats = {
                "discovered": 0,
                "eligible": 0,
                "deferred_discovery": False,
                "next_feed_cursor": start_feed_index,
                "feed_pages": dict(saved_feed_pages or {}),
                "blocked_reason": health.get("reason"),
                "pages_scanned": 0,
                "feeds_count": 0,
            }
            return []

        explicit_locs = [l.strip() for l in (target_location or "").split(",") if l.strip()]
        if search_urls is not None:
            raw_urls = list(search_urls)
        elif explicit_locs:
            from urllib.parse import quote as _url_quote
            from config.service_urls import service_url as _service_url
            from src.core.search_preferences import keywords as _search_keywords
            kws = [k.strip() for k in _search_keywords() if k and k.strip()] or [".NET Developer"]
            raw_urls = [
                _service_url("naukri_search_base")
                + _url_quote(k.replace(" ", "-"))
                + "-jobs-in-"
                + _url_quote(loc.replace(" ", "-"))
                for k in kws
                for loc in explicit_locs
            ]
            if sort_by_date or max_age_days is not None:
                raw_urls = [
                    apply_naukri_search_filters(u, sort_by_date=sort_by_date, job_age_days=max_age_days)
                    for u in raw_urls
                ]
        else:
            raw_urls = naukri_urls(
                sort_by_date=sort_by_date,
                job_age_days=max_age_days,
            )
        if search_urls is not None and sort_by_date:
            urls_to_scrape = [
                apply_naukri_search_filters(u, sort_by_date=True, job_age_days=max_age_days)
                for u in raw_urls
            ]
        else:
            urls_to_scrape = raw_urls

        profile = ProfileRepository().load()
        page_cap = max(1, min(int(max_pages or 50), 50))
        result_cap = max(1, int(max_results or 1000))
        logger.info(
            f"Initiating Naukri scraper across {len(urls_to_scrape)} query feeds "
            f"(Max Age: {max_age_days}d, Max Pages/Feed: {page_cap}, Shared Cap: {result_cap}, "
            f"Excluded Companies: {len(excluded_companies) if excluded_companies else 0})..."
        )

        if not urls_to_scrape:
            self.last_discovery_stats = {
                "discovered": 0,
                "eligible": 0,
                "deferred_discovery": False,
                "next_feed_cursor": 0,
                "blocked_reason": None,
                "pages_scanned": 0,
                "feeds_count": 0,
            }
            return []

        factory = BrowserFactory(platform_name="naukri", headless=self.headless)
        context, page = await factory.init_session()

        if supervised:
            from src.automation.naukri_access import watch_account_responses
            watch_account_responses(page)
        scraped_jobs: List[Dict[str, Any]] = []
        seen_job_ids = set()
        n_feeds = len(urls_to_scrape)
        feed_states = [
            {
                "url": u,
                "page_num": 1,
                "resume_page": max(1, min(int((saved_feed_pages or {}).get(str(idx), 1) or 1), page_cap)),
                "exhausted": False,
                "seen_signatures": set(),
                "consecutive_stale_pages": 0,
            }
            for idx, u in enumerate(urls_to_scrape)
        ]
        ordered_indices = [
            (start_feed_index + offset) % n_feeds for offset in range(n_feeds)
        ]
        deferred_discovery = False
        next_feed_cursor = start_feed_index % n_feeds
        blocked_reason = None
        pages_scanned = 0
        total_cards_seen = 0

        try:
            # Round-robin 1 page per active feed per round so early feeds cannot starve later feeds.
            while len(scraped_jobs) < result_cap and any(not fs["exhausted"] for fs in feed_states):
                if is_shutting_down():
                    blocked_reason = "shutdown"
                    break
                for feed_idx in ordered_indices:
                    if is_shutting_down():
                        blocked_reason = "shutdown"
                        break
                    if len(scraped_jobs) >= result_cap:
                        deferred_discovery = True
                        next_feed_cursor = feed_idx
                        break

                    fs = feed_states[feed_idx]
                    if fs["exhausted"]:
                        continue

                    page_num = fs["page_num"]
                    if page_num > page_cap:
                        fs["exhausted"] = True
                        continue

                    paged_url = self._build_paginated_url(fs["url"], page_num)
                    logger.info(f"Scraping Naukri feed#{feed_idx} (page {page_num}/{page_cap}): {paged_url}")

                    cards = []
                    page_failed = False
                    for attempt in range(3):
                        try:
                            if vars(page).get("_naukri_denied"):
                                from src.automation.naukri_access import problem
                                self.last_session_health = problem("access_denied")
                                blocked_reason = "access_denied"
                                break
                            navigation = await page.goto(paged_url, wait_until="domcontentloaded", timeout=25000)
                            if getattr(navigation, "status", None) == 403 or vars(page).get("_naukri_denied"):
                                from src.automation.naukri_access import problem
                                reject_fn = vars(page).get("_naukri_reject")
                                if reject_fn:
                                    reject_fn("access_denied", 403)
                                self.last_session_health = problem("access_denied")
                                blocked_reason = "access_denied"
                                break
                            await asyncio.sleep(2.5)
                            if supervised or vars(page).get("_naukri_expected"):
                                health = await NaukriAutoApplyEngine.check_page_authenticated(page, navigation)
                                if not health["healthy"]:
                                    self.last_session_health = health
                                    blocked_reason = health["reason"]
                                    break
                                if supervised and await NaukriAutoApplyEngine._detect_daily_quota_limit(page):
                                    from src.core.db.store import set_portal_quota_blocked
                                    set_portal_quota_blocked(get_user_id(), "naukri", reason="daily_quota_expired",
                                                             workflow="batch_apply", message="Quota warning during discovery.")
                                    blocked_reason = "quota_blocked"
                                    break
                            block = await self._detect_page_block(page)
                            if not supervised and block == "rate_limited" and attempt < 2:
                                backoff = 2.0 * (2 ** attempt)
                                logger.warning(f"[RATE-LIMIT] Feed#{feed_idx} p{page_num} rate-limited; backing off {backoff}s")
                                await asyncio.sleep(backoff)
                                continue
                            if block:
                                blocked_reason = block
                                if block == "access_denied":
                                    from src.automation.naukri_access import problem
                                    reject_fn = vars(page).get("_naukri_reject")
                                    if reject_fn:
                                        reject_fn("access_denied", 403)
                                    self.last_session_health = problem("access_denied")
                                logger.warning(f"[NAUKRI-BLOCK] Stopping discovery safely due to {block} on {paged_url}")
                                page_failed = True
                                break
                            cards = await page.query_selector_all(
                                ".srp-jobtuple-wrapper, .cust-job-tuple, .jobTuple, article.jobTuple, article"
                            )
                            break
                        except Exception as e:
                            if vars(page).get("_naukri_denied"):
                                from src.automation.naukri_access import problem
                                self.last_session_health = problem("access_denied")
                                blocked_reason = "access_denied"
                                break
                            if supervised:
                                blocked_reason = "network_error"
                                break
                            if attempt < 2:
                                await asyncio.sleep(1.5 * (attempt + 1))
                                continue
                            logger.warning(f"Error scraping query {paged_url}: {e}")
                            page_failed = True
                            break

                    pages_scanned += 1
                    if blocked_reason:
                        for other in feed_states:
                            other["exhausted"] = True
                        next_feed_cursor = feed_idx
                        break

                    if page_failed or not cards:
                        fs["exhausted"] = True
                        continue

                    total_cards_seen += len(cards)
                    page_sig_ids: List[str] = []
                    known_age_in_page = 0
                    within_age_in_page = 0

                    for card in cards:
                        title_el = await card.query_selector("a.title, .title")
                        if not title_el:
                            continue

                        title = (await title_el.inner_text()).strip()
                        href = await title_el.get_attribute("href")
                        if not href:
                            continue

                        job_id = self.extract_job_id(href)
                        page_sig_ids.append(job_id)

                        date_el = await card.query_selector(".job-post-day, .date, [class*='date']")
                        date_text = (await date_el.inner_text()).strip() if date_el else ""
                        age_days, date_unknown = self.parse_job_age_days_with_meta(date_text)
                        if not date_unknown:
                            known_age_in_page += 1
                            if age_days <= max_age_days:
                                within_age_in_page += 1

                        if job_id in seen_job_ids:
                            continue
                        seen_job_ids.add(job_id)

                        comp_el = await card.query_selector("a.comp-name, .comp-name, .companyInfo a")
                        company = (await comp_el.inner_text()).strip() if comp_el else "Enterprise AI"

                        if excluded_companies and ProfileRepository.is_company_excluded(company, excluded_companies):
                            logger.info(f"[EXCLUDED] Skipping job [{title}] @ [{company}]: Company is in exclusion blacklist.")
                            continue

                        loc_el = await card.query_selector(".loc-wrap span, .location, .locWdth")
                        loc_text = (await loc_el.inner_text()).strip() if loc_el else "Pune / Dubai"

                        exp_el = await card.query_selector(".exp-wrap span, .experience")
                        exp_text = (await exp_el.inner_text()).strip() if exp_el else "3+ YOE"

                        if (not date_unknown) and age_days > max_age_days:
                            logger.debug(f"Skipping job [{title}]: age {age_days}d exceeds {max_age_days}d cutoff.")
                            continue

                        is_rel, skip_reason = self._is_job_relevant(
                            loc_text, exp_text, profile, target_location=target_location
                        )
                        if not is_rel:
                            logger.info(f"[FILTERED] Skipping [{title}] @ [{company}]: {skip_reason}")
                            continue

                        priority = compute_discovery_priority(age_days, date_unknown=date_unknown)
                        scraped_jobs.append({
                            "job_id": job_id,
                            "title": title,
                            "company": company,
                            "url": href,
                            "location": loc_text,
                            "experience": exp_text,
                            "date_posted_str": date_text or "Date Unknown",
                            "age_days": age_days,
                            "date_unknown": date_unknown,
                            "priority": priority,
                            "feed_index": feed_idx,
                            "scraped_at": datetime.now(timezone.utc).isoformat(),
                        })
                        if len(scraped_jobs) >= result_cap:
                            deferred_discovery = True
                            next_feed_cursor = (feed_idx + 1) % n_feeds
                            break

                    # Detect repeated page signatures (portal looped back to page 1 or duplicate page)
                    sig = tuple(page_sig_ids)
                    if sig and sig in fs["seen_signatures"]:
                        logger.info(f"[PAGINATION] Repeated page signature on feed#{feed_idx} p{page_num}; stopping feed.")
                        fs["exhausted"] = True
                        continue
                    if sig:
                        fs["seen_signatures"].add(sig)

                    # Adaptive age boundary check: do not stop on a single promoted/out-of-order card.
                    # Require 2 consecutive pages where known-date cards all exceed max_age_days.
                    if known_age_in_page > 0 and within_age_in_page == 0:
                        fs["consecutive_stale_pages"] += 1
                    else:
                        fs["consecutive_stale_pages"] = 0

                    if fs["consecutive_stale_pages"] >= 2:
                        logger.info(
                            f"[PAGINATION] Feed#{feed_idx} hit verified age boundary "
                            f"({fs['consecutive_stale_pages']} consecutive pages > {max_age_days}d)."
                        )
                        fs["exhausted"] = True
                    else:
                        # Always inspect page 1 first so newly posted 0d jobs are never missed,
                        # then resume deeper deferred pagination if a previous scan stopped mid-feed.
                        if fs["page_num"] == 1 and fs["resume_page"] > 1:
                            fs["page_num"] = fs["resume_page"]
                            fs["resume_page"] = 1
                        else:
                            fs["page_num"] += 1

                    if len(scraped_jobs) >= result_cap:
                        break

            persisted_feed_pages = {
                str(idx): (1 if fs["exhausted"] else min(fs["page_num"], page_cap))
                for idx, fs in enumerate(feed_states)
            }
            self.last_discovery_stats = {
                "discovered": len(scraped_jobs),
                "raw_cards_inspected": total_cards_seen,
                "unique_inspected": len(seen_job_ids),
                "eligible": len(scraped_jobs),
                "deferred_discovery": deferred_discovery,
                "next_feed_cursor": next_feed_cursor,
                "feed_pages": persisted_feed_pages,
                "blocked_reason": blocked_reason,
                "pages_scanned": pages_scanned,
                "feeds_count": n_feeds,
                "last_scan_at": datetime.now(timezone.utc).isoformat(),
            }
            logger.info(
                f"Naukri Scraper finished. Located {len(scraped_jobs)} qualified jobs within {max_age_days}d "
                f"(pages_scanned={pages_scanned}, deferred={deferred_discovery}, blocked={blocked_reason})."
            )
            return scraped_jobs

        finally:
            await factory.close()

    async def run_autonomous_apply_cycle(
        self,
        max_jobs_to_apply: int = 100,
        max_age_days: int = 30,
        dry_run: bool = True,
        target_location: str = "",
        excluded_companies: Optional[List[str]] = None,
        source_workflow: str = "batch_apply",
        **kwargs,
    ) -> Dict[str, Any]:
        """Complete Autonomous Cycle: Discover up to 1000 jobs across feeds, persist backlog in SQLite,
        rank by freshness + anti-starvation aging, revalidate before apply, and apply up to limit.
        """
        from src.core.locks import register_active_worker, unregister_active_worker

        register_active_worker()
        try:
            return await self._run_autonomous_apply_cycle_impl(
                max_jobs_to_apply=max_jobs_to_apply,
                max_age_days=max_age_days,
                dry_run=dry_run,
                target_location=target_location,
                excluded_companies=excluded_companies,
                source_workflow=source_workflow,
                **kwargs,
            )
        finally:
            unregister_active_worker()

    async def _run_autonomous_apply_cycle_impl(
        self,
        max_jobs_to_apply: int = 100,
        max_age_days: int = 30,
        dry_run: bool = True,
        target_location: str = "",
        excluded_companies: Optional[List[str]] = None,
        source_workflow: str = "batch_apply",
        **kwargs,
    ) -> Dict[str, Any]:
        uid = get_user_id()
        try:
            user_cfg = load_user_settings(uid)
        except Exception:
            user_cfg = settings

        supervised = bool(kwargs.pop("supervised", False))
        if supervised and (dry_run or source_workflow != "batch_apply"):
            raise ValueError("Supervision requires live Naukri Batch Apply")
        repo = ProfileRepository()
        if excluded_companies is None:
            excluded_companies = repo.get_excluded_companies()
        elif supervised:
            excluded_companies = list(dict.fromkeys([*repo.get_excluded_companies(), *excluded_companies]))

        def stopped(reason):
            return {"status": "stopped", "stop_reason": reason, "jobs_scraped": 0,
                    "jobs_targeted": 0, "applications_executed": [], "dry_run": False}

        if supervised and not self._supervised_integrity():
            return stopped("integrity_error")

        max_pages_per_feed = max(1, min(int(getattr(user_cfg, "MAX_PAGES_PER_FEED", 50) or 50), 50))
        max_discovered = max(1, int(getattr(user_cfg, "MAX_DISCOVERED_JOBS", 1000) or 1000))
        max_queue_backlog = max(1, int(getattr(user_cfg, "MAX_QUEUE_BACKLOG", 1000) or 1000))

        # Expire stale queued items only beyond supported retention window (>= 30d),
        # so a shorter 7d workflow never permanently expires valid 8d-30d backlog.
        if is_shutting_down():
            return {"status": "shutdown", "jobs_scraped": 0, "jobs_targeted": 0, "applications_executed": [], "dry_run": dry_run}
        if not dry_run:
            q_state = load_portal_quota_state(uid, "naukri")
            if q_state.get("blocked"):
                if not q_state.get("notified"):
                    logger.warning(f"[NAUKRI-QUOTA] Live apply blocked for user {uid}: {q_state.get('message')}")
                    mark_portal_quota_notified(uid, "naukri")
                return {
                    "status": "quota_blocked",
                    "quota_blocked": True,
                    "quota_reason": q_state.get("reason", "daily_quota_expired"),
                    "message": q_state.get("message") or "Naukri daily application quota is currently blocked.",
                    "jobs_scraped": 0,
                    "already_applied_skipped": 0,
                    "excluded_companies_skipped": 0,
                    "jobs_targeted": 0,
                    "applications_executed": [],
                    "max_age_days": max_age_days,
                    "target_location": target_location,
                    "dry_run": dry_run,
                }
        retention_days = max(30, int(max_age_days or 30))
        expired_in_backlog = expire_stale_queued_jobs(uid, max_age_days=retention_days)
        requeued_deferred = requeue_deferred_jobs(
            uid,
            max_queue_backlog=max_queue_backlog,
            dry_run=(True if dry_run else None),
            portal="naukri",
            supervised=supervised,
        )
        prev_discovery = load_discovery_state(uid)
        start_feed_index = int(prev_discovery.get("feed_cursor", 0) or 0)
        saved_feed_pages = prev_discovery.get("feed_pages") or {}

        logger.info(
            f"=== Starting Autonomous Naukri Auto-Apply Cycle (Limit: {max_jobs_to_apply}, "
            f"MaxAge: {max_age_days}d, DryRun: {dry_run}, BacklogCap: {max_queue_backlog}, "
            f"ExpiredFromBacklog: {expired_in_backlog}, RequeuedDeferred: {requeued_deferred}) ==="
        )

        ledger = self.load_applied_ledger()
        self.last_session_health = {"healthy": True, "reason": "ok", "message": ""}
        self.last_discovery_stats = {}
        has_explicit_loc = bool((target_location or "").strip())
        scraped_jobs = await self.scrape_recent_jobs(
            max_age_days=max_age_days,
            max_results=max_discovered,
            excluded_companies=excluded_companies,
            max_pages=max_pages_per_feed,
            start_feed_index=0 if has_explicit_loc else start_feed_index,
            saved_feed_pages={} if has_explicit_loc else saved_feed_pages,
            target_location=target_location,
            **({"supervised": True} if supervised else {}),
        )
        if supervised and (not self.last_session_health.get("healthy") or self.last_discovery_stats.get("blocked_reason")):
            return stopped(self.last_discovery_stats.get("blocked_reason") or self.last_session_health.get("reason"))
        if not self.last_session_health.get("healthy"):
            return {
                "status": self.last_session_health.get("reason", "session_expired"),
                "stop_reason": self.last_session_health.get("reason", "auth_unverified"),
                "message": self.last_session_health.get("message"),
                "jobs_scraped": 0,
                "already_applied_skipped": 0,
                "excluded_companies_skipped": 0,
                "jobs_targeted": 0,
                "applications_executed": [],
                "dry_run": dry_run,
            }

        # Deduplicate against SQLite ledger (separating dry-run and live states) and company exclusions
        from src.automation.apply_cycle_helper import LiveAttemptBudget, execute_leased_apply_cycle, filter_unapplied_jobs

        unapplied_jobs, already_applied_count, excluded_skipped_count = filter_unapplied_jobs(
            scraped_jobs,
            ledger,
            dry_run=dry_run,
            excluded_companies=excluded_companies,
            portal_label="Naukri",
        )

        failed_ids = set()
        if supervised:
            from src.core.db.store import supervised_failure_ids
            failed_ids = supervised_failure_ids(uid)
            unapplied_jobs = [j for j in unapplied_jobs if j["job_id"] not in failed_ids]

        # Persist ALL eligible unapplied jobs into SQLite backlog in a single transaction
        prepared_jobs = []
        for job in unapplied_jobs:
            age_days = job.get("age_days", 0)
            date_unknown = bool(job.get("date_unknown", False))
            priority = int(job.get("priority") or compute_discovery_priority(age_days, date_unknown=date_unknown))
            prepared_jobs.append({**job, "priority": priority, "dry_run": dry_run})

        bulk_res = enqueue_jobs_bulk(
            uid,
            prepared_jobs,
            portal="naukri",
            source_workflow=source_workflow,
            dry_run=dry_run,
            max_queue_backlog=max_queue_backlog,
            allow_live_promotion=not dry_run,
            supervised=supervised,
        )
        enqueued_count = int(bulk_res.get("enqueued", 0) or 0)
        backlog_saturated = bool(bulk_res.get("backlog_saturated", False))

        # Persist discovery stats, feed cursor, and per-feed page progress for restart recovery
        disc_stats = dict(getattr(self, "last_discovery_stats", {}) or {})
        save_discovery_state(
            uid,
            {
                "discovered": int(disc_stats.get("discovered", len(scraped_jobs)) or len(scraped_jobs)),
                "raw_cards_inspected": int(disc_stats.get("raw_cards_inspected", 0) or 0),
                "unique_inspected": int(disc_stats.get("unique_inspected", len(scraped_jobs)) or len(scraped_jobs)),
                "eligible": len(unapplied_jobs),
                "enqueued": enqueued_count,
                "workflow": source_workflow,
                "backlog_saturated": backlog_saturated,
                "deferred_discovery": bool(disc_stats.get("deferred_discovery", False)),
                "feed_cursor": int(disc_stats.get("next_feed_cursor", 0) or 0),
                "feed_pages": dict(disc_stats.get("feed_pages") or {}),
                "blocked_reason": disc_stats.get("blocked_reason"),
                "last_scan_at": disc_stats.get("last_scan_at") or datetime.now(timezone.utc).isoformat(),
            },
        )

        direct_only_opt = kwargs.pop("direct_only", None)
        direct_only = supervised or ((not dry_run) if direct_only_opt is None else bool(direct_only_opt))

        # Revalidate and rank candidate jobs from BOTH existing SQLite backlog and newly discovered jobs
        queued_rows = list_queue_items(uid, statuses=("queued",))
        backlog_candidates: List[Dict[str, Any]] = []
        invalid_queue_updates: Dict[str, Tuple[str, Optional[str]]] = {}
        seen_candidate_ids = set()
        now_utc = datetime.now(timezone.utc)
        profile = repo.load()
        configured_keywords = [k.strip().lower() for k in user_keywords() if k and k.strip()]

        def _revalidate_candidate(cand: Dict[str, Any], created_raw: Optional[str]) -> Tuple[bool, Optional[str], Optional[str]]:
            # 1. Ledger revalidation (exclude confirmed live, uncertain, or exhausted failures before attempt limits)
            rem, _, _ = filter_unapplied_jobs([cand], ledger, dry_run=dry_run, excluded_companies=None, portal_label="Naukri")
            if not rem:
                return False, "skipped", "Already applied, uncertain, or max retries in ledger."
            # 2. Company exclusion revalidation
            comp = cand.get("company") or ""
            if excluded_companies and ProfileRepository.is_company_excluded(comp, excluded_companies):
                return False, "skipped", f"Company '{comp}' is now in exclusion blacklist."
            # 3. Current keywords revalidation (defer temporarily instead of permanently skipping)
            if configured_keywords:
                hay = f"{cand.get('title', '')} {cand.get('url', '')}".lower()
                if not any(all(tok in hay for tok in kw.split()) for kw in configured_keywords):
                    return False, "deferred", "Temporarily deferred: does not match current search keywords."
            # 4. Current location & experience revalidation (workflow target_location mismatches stay queued)
            loc_text = str(cand.get("location") or "")
            exp_text = str(cand.get("experience") or "")
            if not exp_text:
                m_url_exp = re.search(r"(\d+)-to-(\d+)-years", str(cand.get("url") or "").lower())
                if m_url_exp:
                    exp_text = f"{m_url_exp.group(1)}-{m_url_exp.group(2)} Yrs"
            if loc_text or exp_text:
                is_rel, skip_reason = self._is_job_relevant(
                    loc_text, exp_text, profile, target_location=target_location
                )
                if not is_rel:
                    if target_location and target_location.strip():
                        return False, "skip_cycle", f"Workflow target_location '{target_location}' mismatch: {skip_reason}"
                    return False, "deferred", f"Temporarily deferred: {skip_reason}"
            # 5. Elapsed posting age revalidation: only permanently expire beyond retention_days (>=30d);
            # jobs within retention_days but outside current workflow max_age_days stay queued for 30d workflows.
            elapsed_days = 0.0
            if isinstance(created_raw, str):
                try:
                    dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    elapsed_days = max(0.0, (now_utc - dt).total_seconds() / 86400.0)
                except Exception:
                    pass
            date_unknown = bool(cand.get("date_unknown"))
            base_age = cand.get("age_days")
            est_age = elapsed_days if (date_unknown or base_age is None) else (float(base_age) + elapsed_days)
            if est_age > float(retention_days):
                return False, "expired", f"Estimated age {est_age:.1f}d exceeds {retention_days}d retention limit."
            if est_age > float(max_age_days):
                return False, "skip_cycle", f"Age {est_age:.1f}d exceeds {max_age_days}d workflow window (retained in backlog)."
            return True, None, None

        # Sort by effective priority (freshness bucket + anti-starvation aging); in live mode, prefer already-live items on ties
        def _rank_queued(row: Dict[str, Any]) -> Tuple[int, int, str]:
            base_prio = int(row.get("priority", 0) or 0)
            created_raw = row.get("created_at")
            aging = 0
            if isinstance(created_raw, str):
                try:
                    dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    hours = max(0.0, (now_utc - dt).total_seconds() / 3600.0)
                    aging = min(80, int(hours // 6) * 5)
                except Exception:
                    pass
            is_live_item = 0 if bool((row.get("payload") or {}).get("dry_run", True)) else 1
            return (base_prio + aging, is_live_item, str(row.get("created_at") or ""))

        for qrow in sorted((r for r in queued_rows if r.get("portal") == "naukri"), key=_rank_queued, reverse=True):
            payload = dict(qrow.get("payload") or {})
            row_dry = bool(payload.get("dry_run", True))
            # Dry-Run must never consume live work; explicitly authorized Live Mode may promote eligible Dry-Run backlog.
            if dry_run and (not row_dry):
                continue
            if not dry_run:
                payload["dry_run"] = False
            jid = qrow.get("job_id")
            if not jid or jid in seen_candidate_ids or jid in failed_ids:
                continue
            payload.setdefault("job_id", jid)
            payload.setdefault("title", qrow.get("title", ""))
            payload.setdefault("company", qrow.get("company", ""))
            payload.setdefault("url", qrow.get("url", ""))
            payload.setdefault("location", qrow.get("location", ""))

            valid, invalid_status, invalid_reason = _revalidate_candidate(payload, qrow.get("created_at"))
            if not valid:
                if invalid_status != "skip_cycle":
                    invalid_queue_updates[jid] = (invalid_status or "skipped", invalid_reason)
                continue

            seen_candidate_ids.add(jid)
            backlog_candidates.append(payload)

        if invalid_queue_updates:
            mark_queue_items_status(uid, invalid_queue_updates)

        # Live work must come from the revalidated queue. Never append a stale
        # scrape after a concurrent claim, deferral or eligibility rejection.
        if dry_run:
            for job in unapplied_jobs:
                if job["job_id"] not in seen_candidate_ids:
                    seen_candidate_ids.add(job["job_id"])
                    backlog_candidates.append(job)

        logger.info(
            f"Discovery Stats: Scraped {len(scraped_jobs)} fresh jobs (<= {max_age_days}d). "
            f"Already applied: {already_applied_count}. Excluded: {excluded_skipped_count}. "
            f"Eligible: {len(unapplied_jobs)}. Enqueued: {enqueued_count}. Backlog Candidates: {len(backlog_candidates)}."
        )

        if self.last_session_health and not self.last_session_health.get("healthy"):
            return {
                "status": "stopped" if self.last_session_health.get("reason") == "access_denied" else str(self.last_session_health.get("reason") or "auth_required"),
                "stop_reason": "auth_required",
                "auth_reason": self.last_session_health.get("reason"),
                "message": self.last_session_health.get("message"),
                "jobs_scraped": len(scraped_jobs),
                "jobs_targeted": 0,
                "applications_executed": [],
                "dry_run": dry_run,
            }

        budget = None if dry_run else LiveAttemptBudget(max_jobs_to_apply, supervised=supervised)
        apply_queue = backlog_candidates if budget else backlog_candidates[:max_jobs_to_apply]
        apply_engine = NaukriAutoApplyEngine(headless=self.headless, dry_run=dry_run, allow_external_ats=(not direct_only))

        apply_engine.supervised = supervised

        async def _apply_one(job: Dict[str, Any]) -> Dict[str, Any]:
            return await apply_engine.apply_to_job(
                job_url=job["url"],
                location=target_location,
                dry_run=dry_run,
                excluded_companies=excluded_companies,
                job_info=job,
            )

        applied_results, ledger = await execute_leased_apply_cycle(
            apply_queue=apply_queue,
            ledger=ledger,
            portal="naukri",
            source_workflow=source_workflow,
            dry_run=dry_run,
            excluded_companies=excluded_companies,
            apply_fn=_apply_one,
            record_fn=self._mirror_recorded_entry if budget else self._record_ledger_entry,
            delay_seconds=4.0,
            portal_label="Naukri",
            budget=budget,
            integrity_check=self._supervised_integrity if supervised else None,
        )
        if budget:
            logger.info(f"[NAUKRI] {source_workflow} attempt summary: {budget.report()}")

        quota_after = load_portal_quota_state(uid, "naukri") if not dry_run else {"blocked": False}
        final_status = "quota_blocked" if quota_after.get("blocked") else "cycle_completed"
        if budget and budget.stop_reason == "auth_required":
            final_status = "stopped"
        if supervised and budget.stop_reason not in (None, "attempt_limit", "inspection_limit", "time_limit", "quota_blocked"):
            final_status = "stopped"
        return {
            "status": final_status,
            "stop_reason": budget.report()["stop_reason"] if budget else None,
            "quota_blocked": bool(quota_after.get("blocked", False)),
            "quota_reason": quota_after.get("reason"),
            "jobs_scraped": len(scraped_jobs),
            "already_applied_skipped": already_applied_count,
            "excluded_companies_skipped": excluded_skipped_count,
            "excluded_companies": excluded_companies,
            "enqueued_to_backlog": enqueued_count,
            "backlog_saturated": backlog_saturated,
            "expired_from_backlog": expired_in_backlog,
            "jobs_targeted": budget.attempted if budget else len(apply_queue),
            **({"attempt_summary": budget.report()} if budget else {}),
            "applications_executed": applied_results,
            "total_ledger_count": len(ledger),
            "max_age_days": max_age_days,
            "target_location": target_location,
            "roles": configured_keywords,
            "dry_run": dry_run,
        }


# =============================================================================
# CLI RUNNER
# =============================================================================
if __name__ == "__main__":
    import argparse
    from rich.console import Console
    from rich.table import Table

    parser = argparse.ArgumentParser(description="Autonomous Naukri Job Scraper & Auto-Apply Engine (<= 30d)")
    parser.add_argument("--limit", type=int, default=100, help="Maximum number of fresh jobs to apply to in this cycle")
    parser.add_argument("--max-age", type=int, default=30, help="Maximum job posting age in days (default: 30)")
    parser.add_argument("--submit", action="store_true", help="Live submit applications (default: safe dry-run)")
    parser.add_argument("--location", type=str, default="Pune, India", choices=["Pune, India", "Dubai, UAE"])
    parser.add_argument("--interactive", action="store_true", help="Run headed Edge browser to observe live")

    args = parser.parse_args()
    console = Console()

    scraper = NaukriJobScraper(headless=False if args.interactive else None)
    summary = asyncio.run(scraper.run_autonomous_apply_cycle(
        max_jobs_to_apply=args.limit,
        max_age_days=args.max_age,
        dry_run=not args.submit,
        target_location=args.location,
    ))

    table = Table(title="🤖 Autonomous Naukri Auto-Apply Summary")
    table.add_column("Company", style="cyan")
    table.add_column("Title", style="white")
    table.add_column("Age", style="yellow")
    table.add_column("Path", style="magenta")
    table.add_column("Status", style="green")

    for item in summary.get("applications_executed", []):
        j = item.get("job", {})
        r = item.get("result", {})
        table.add_row(
            j.get("company", "N/A"),
            j.get("title", "N/A"),
            f"{j.get('age_days', 0)}d ({j.get('date_posted_str', '')})",
            r.get("path", "N/A"),
            r.get("status", "N/A"),
        )

    console.print(table)
    console.print(f"[bold green]Ledger Total:[/bold green] {summary.get('total_ledger_count')} jobs tracked.")
