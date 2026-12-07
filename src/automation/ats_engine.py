import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from playwright.async_api import Page, ElementHandle

from config.settings import settings
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository
from src.core.llm_router import LLMRouter
from src.automation.pending_questions_manager import (
    PendingQuestionsManager,
    is_non_answerable_question,
)


async def strict_post_submit_verify(
    page: Page,
    submit_btn: Any,
    portal_type: str,
    dry_run: bool,
) -> Dict[str, Any]:
    """Verify form readiness, guard against login walls/CAPTCHAs/errors, and require current-submit evidence."""
    from src.automation.submission_state import (
        ATTEMPT_CONFIRMED,
        ATTEMPT_PRE_SUBMISSION,
        ATTEMPT_SUBMITTED_UNCONFIRMED,
    )

    label = portal_type.title()
    if not submit_btn or not await submit_btn.is_visible():
        return {
            "portal_type": portal_type,
            "status": "failed",
            "attempt_state": ATTEMPT_PRE_SUBMISSION,
            "clicked_apply": False,
            "message": f"{label} Submit button not reached (not submitted).",
        }

    has_pw = bool(await page.query_selector("input[type='password']:visible"))
    if has_pw:
        return {
            "portal_type": portal_type,
            "status": "failed",
            "attempt_state": ATTEMPT_PRE_SUBMISSION,
            "clicked_apply": False,
            "message": f"{label} portal requires login/account sign-in (not submitted).",
        }

    has_captcha = bool(
        await page.query_selector(
            "input[name*='captcha' i]:visible, input[placeholder*='captcha' i]:visible, "
            ".g-recaptcha:visible, iframe[src*='recaptcha']:visible, iframe[src*='turnstile']:visible"
        )
    )
    if has_captcha:
        return {
            "portal_type": portal_type,
            "status": "failed",
            "attempt_state": ATTEMPT_PRE_SUBMISSION,
            "clicked_apply": False,
            "message": f"{label} form requires CAPTCHA verification (not submitted).",
        }

    if dry_run:
        return {
            "portal_type": portal_type,
            "status": "applied",
            "attempt_state": ATTEMPT_CONFIRMED,
            "clicked_apply": False,
            "message": f"{label} application verified in safe dry-run mode.",
        }

    submitted_clicked = False
    try:
        pre_url = (page.url or "").lower().split("?")[0]
        pre_body = ""
        try:
            pre_body = (await page.inner_text("body") or "").lower()
        except Exception:
            try:
                pre_body = str(await page.evaluate("() => (document.body && document.body.innerText) || ''") or "").lower()
            except Exception:
                pre_body = ""

        await submit_btn.scroll_into_view_if_needed()
        submitted_clicked = True
        await submit_btn.click()
        await asyncio.sleep(3)

        if bool(await page.query_selector("input[type='password']:visible")):
            return {
                "portal_type": portal_type,
                "status": "failed",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": True,
                "message": f"{label} portal redirected to login/sign-in after submit (not submitted).",
            }
        if bool(await page.query_selector(
            "input[name*='captcha' i]:visible, input[placeholder*='captcha' i]:visible, "
            ".g-recaptcha:visible, iframe[src*='recaptcha']:visible, iframe[src*='turnstile']:visible"
        )):
            return {
                "portal_type": portal_type,
                "status": "failed",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": True,
                "message": f"{label} triggered CAPTCHA after submit (not submitted).",
            }

        has_invalid = False
        try:
            has_invalid = bool(await page.evaluate("() => !!document.querySelector('form :invalid')"))
        except Exception:
            pass
        if has_invalid:
            return {
                "portal_type": portal_type,
                "status": "failed",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": True,
                "message": f"{label} form blocked by missing required fields (not submitted).",
            }

        try:
            err_el = await page.query_selector(
                ".error:visible, .field-error:visible, .form-error:visible, .alert-danger:visible, [role='alert']:visible"
            )
            if err_el:
                err_txt = ((await err_el.inner_text()) or "").strip()
                if err_txt and any(w in err_txt.lower() for w in ("error", "required", "invalid", "failed", "unable", "fix")):
                    return {
                        "portal_type": portal_type,
                        "status": "failed",
                        "attempt_state": ATTEMPT_PRE_SUBMISSION,
                        "clicked_apply": True,
                        "message": f"{label} form returned validation/server error: {err_txt[:120]}",
                    }
        except Exception:
            pass

        post_url = (page.url or "").lower().split("?")[0]
        body_text = ""
        try:
            body_text = (await page.inner_text("body") or "").lower()
        except Exception:
            try:
                body_text = str(await page.evaluate("() => (document.body && document.body.innerText) || ''") or "").lower()
            except Exception:
                body_text = ""

        confirmation_phrases = (
            "thank you for applying",
            "thanks for applying",
            "thank you for your application",
            "your application has been submitted",
            "application has been submitted",
            "we have received your application",
            "your application has been received",
            "application sent",
            "applied successfully",
        )
        url_tokens = (
            "/confirmation",
            "/thank-you",
            "/thank_you",
            "/application-received",
            "/application-submitted",
        )
        url_confirmed = post_url != pre_url and any(tok in post_url for tok in url_tokens)
        text_confirmed = any(
            phrase in body_text and phrase not in pre_body
            for phrase in confirmation_phrases
        )

        if not (url_confirmed or text_confirmed):
            return {
                "portal_type": portal_type,
                "status": "failed",
                "uncertain": True,
                "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
                "clicked_apply": True,
                "message": f"{label} submission unconfirmed (no new post-submit confirmation indicator; marked uncertain to prevent duplicate retry).",
            }

        return {
            "portal_type": portal_type,
            "status": "applied",
            "attempt_state": ATTEMPT_CONFIRMED,
            "clicked_apply": True,
            "message": f"{label} application submitted and confirmed.",
        }
    except Exception as exc:
        if submitted_clicked and not dry_run:
            return {
                "portal_type": portal_type,
                "status": "uncertain",
                "uncertain": True,
                "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
                "clicked_apply": True,
                "message": f"{label} submission interrupted after click: {exc}",
            }
        return {
            "portal_type": portal_type,
            "status": "failed",
            "attempt_state": ATTEMPT_PRE_SUBMISSION,
            "clicked_apply": False,
            "message": f"{label} submission failed: {exc}",
        }


class AdaptiveExternalApplyEngine:
    """Intelligent, site-adaptive Playwright automation engine for external career portals,

    ATS systems (Lever, Greenhouse, SmartRecruiters, Ashby, Workday, Taleo, Workable, BambooHR),
    and custom company application pages with dynamic questionnaires.
    """

    def __init__(self, page: Page, candidate_data: Dict[str, Any]):
        self.page = page
        self.candidate = candidate_data
        self.personal = candidate_data.get("personal", {})
        self.profile_repo = ProfileRepository()
        self.pending_mgr = PendingQuestionsManager()
        self.llm_router = LLMRouter()

    # =========================================================================
    # PORTAL TYPE DETECTION
    # =========================================================================
    async def detect_portal_type(self) -> str:
        """Analyze page URL and DOM markers to identify the specific ATS or career platform."""
        url = self.page.url.lower()

        if "myworkdayjobs.com" in url or "workday" in url or bool(await self.page.query_selector("[data-automation-id]")):
            return "workday"
        if "lever.co" in url or bool(await self.page.query_selector(".lever-form, [data-qa='btn-apply']")):
            return "lever"
        if "greenhouse.io" in url or bool(await self.page.query_selector("#application_form, [data-qa='greenhouse']")):
            return "greenhouse"
        if "smartrecruiters.com" in url or "smrtr.io" in url or bool(await self.page.query_selector("smart-apply, [data-qa='smartrecruiters']")):
            return "smartrecruiters"
        if "ashbyhq.com" in url or bool(await self.page.query_selector("[class*='ashby']")):
            return "ashby"
        if "workable.com" in url:
            return "workable"
        if "taleo.net" in url or "oraclecloud.com" in url:
            return "taleo"
        if "bamboohr.com" in url:
            return "bamboohr"

        return "universal_custom"

    # =========================================================================
    # ADAPTIVE MULTI-STEP APPLICATION ORCHESTRATION
    # =========================================================================
    async def apply_adaptively(
        self,
        pdf_path: Path,
        is_dubai: bool = False,
        dry_run: bool = True,
        max_steps: int = 5,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute intelligent, site-adaptive form filling across any ATS or custom portal.

        Adapts dynamically to the site's layout, multi-step wizards, and custom questions.
        """
        portal_type = await self.detect_portal_type()
        logger.info(f"Adaptive ATS Engine: Detected portal architecture [{portal_type.upper()}] on {self.page.url[:60]}...")

        # 1. Specialized fast-path handlers if available
        if portal_type == "lever":
            return await self._apply_lever_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)
        elif portal_type == "greenhouse":
            return await self._apply_greenhouse_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)
        elif portal_type == "smartrecruiters":
            return await self._apply_smartrecruiters_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)
        elif portal_type == "ashby":
            return await self._apply_ashby_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)

        # 2. Universal Adaptive Multi-Step Form Engine
        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=max_steps,
            job_info=job_info,
        )

    # =========================================================================
    # UNIVERSAL MULTI-STEP ADAPTIVE ENGINE
    # =========================================================================
    async def _has_form_fields(self) -> bool:
        """Check if any application form fields (inputs, file uploads, textareas) are visible."""
        selectors = [
            "input[type='file']",
            "input[name*='name' i]",
            "input[id*='name' i]",
            "input[name*='email' i]",
            "input[type='email']",
            "textarea",
            "form input",
        ]
        for sel in selectors:
            try:
                el = await self.page.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                pass
        return False

    async def _find_and_engage_apply_trigger(self) -> bool:
        """Find and click the initial 'Apply Now' or 'Apply on company site' button to reveal the form."""
        triggers = [
            "[data-automation-id='job-apply-button']",
            "button:has-text('Apply on company site')",
            "button:has-text('Apply for this job')",
            "button:has-text('Apply Now')",
            "button:has-text('Apply')",
            "a:has-text('Apply on company site')",
            "a:has-text('Apply for this job')",
            "a:has-text('Apply Now')",
            "a:has-text('Apply')",
            "[data-qa='btn-apply']",
            "[data-test='apply-button']",
        ]
        for sel in triggers:
            try:
                el = await self.page.query_selector(sel)
                if el and await el.is_visible():
                    logger.info(f"Adaptive ATS: Engaging entry apply trigger: {sel}")
                    await el.scroll_into_view_if_needed()
                    await el.click()
                    await asyncio.sleep(2.5)
                    await self.page.wait_for_load_state("domcontentloaded")
                    return True
            except Exception as e:
                logger.debug(f"Trigger {sel} failed: {e}")
        return False

    async def _execute_universal_multistep_flow(
        self,
        pdf_path: Path,
        is_dubai: bool,
        dry_run: bool,
        max_steps: int,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Iteratively scan, adaptively answer questions, upload resume, and navigate
        multi-step application flows (Step 1 -> Next -> Step 2 -> Submit).
        """
        report = {
            "portal_type": "universal_custom",
            "steps_completed": 0,
            "fields_filled": [],
            "questions_answered": [],
            "unknown_questions": [],
            "resume_uploaded": False,
            "status": "applied",
            "message": "",
            "errors": [],
            "proof_screenshot": None,
        }

        # Check if form fields are visible on landing; if not, look for entry apply trigger
        has_fields = await self._has_form_fields()
        if not has_fields:
            logger.info("Adaptive ATS: No form fields visible on landing page. Searching for apply entry trigger...")
            triggered = await self._find_and_engage_apply_trigger()
            if triggered:
                await asyncio.sleep(2)

        for step_idx in range(1, max_steps + 1):
            logger.info(f"Adaptive ATS: Scanning application form at Step {step_idx} of {max_steps}...")
            await self.page.wait_for_load_state("domcontentloaded")
            await asyncio.sleep(1.5)

            # A. Upload resume if file input is present
            if not report["resume_uploaded"]:
                uploaded = await self._upload_file(pdf_path)
                if uploaded:
                    report["resume_uploaded"] = True
                    report["fields_filled"].append("resume_pdf")

            # B. Fill standard personal fields (Name, Email, Phone, URLs)
            std_fields = await self._fill_standard_contact_fields(is_dubai=is_dubai)
            report["fields_filled"].extend(std_fields)

            # C. Discover and adaptively answer custom questionnaires
            step_qa = await self._adaptively_answer_visible_questions(is_dubai=is_dubai, job_info=job_info)
            report["questions_answered"].extend(step_qa.get("answered", []))
            if step_qa.get("unknown"):
                report["unknown_questions"].extend(step_qa["unknown"])

            # D. Auto-check consent, privacy, and terms checkboxes
            await self._accept_all_consent_checkboxes()

            report["steps_completed"] = step_idx

            # E. Check for Submit button on current step
            submit_btn = await self._find_submit_button()
            if submit_btn and await submit_btn.is_visible():
                logger.info(f"Adaptive ATS: Located final Submit button on step {step_idx}.")
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                proof_file = settings.SCREENSHOTS_DIR / f"ats_verification_{timestamp}.png"
                try:
                    await self.page.screenshot(path=str(proof_file), full_page=True)
                    report["proof_screenshot"] = str(proof_file)
                except Exception as sc_err:
                    logger.debug(f"Adaptive ATS screenshot capture failed: {sc_err}")

                verify_res = await self._submit_and_verify(submit_btn, "universal_custom", dry_run)
                report["status"] = verify_res.get("status", "failed")
                report["message"] = verify_res.get("message", "")
                if verify_res.get("attempt_state"):
                    report["attempt_state"] = verify_res.get("attempt_state")
                if "clicked_apply" in verify_res:
                    report["clicked_apply"] = bool(verify_res.get("clicked_apply"))
                if verify_res.get("uncertain"):
                    report["uncertain"] = True
                if report["status"] == "failed":
                    logger.warning(f"Adaptive ATS: {report['message']}")
                else:
                    logger.info(f"Adaptive ATS: {report['message']}")
                return report

            # F. Check for Next / Continue / Proceed button for multi-step flows
            next_btn = await self._find_next_button()
            if next_btn and await next_btn.is_visible():
                btn_text = (await next_btn.inner_text()).strip()
                logger.info(f"Adaptive ATS: Stepping to next phase using '{btn_text}' button...")
                try:
                    await next_btn.scroll_into_view_if_needed()
                    await next_btn.click()
                    await asyncio.sleep(2.5)
                    continue  # Proceed to next step iteration
                except Exception as step_err:
                    logger.warning(f"Adaptive ATS: Failed clicking progression button: {step_err}")
                    break
            else:
                # Neither Next nor Submit button found — we are done or single-page
                logger.info("Adaptive ATS: No further progression buttons identified. Form filling cycle complete.")
                break

        # If the loop exited without reaching a Submit button, mark as failed so unsubmitted
        # login walls (e.g., company Sign-In portals) are never falsely recorded as applied.
        if not report["message"]:
            is_login_wall = False
            try:
                has_pw = bool(await self.page.query_selector("input[type='password']:visible"))
                body_text = ((await self.page.inner_text("body")) or "").lower()[:1500]
                login_phrases = ("already have an account", "sign in to apply", "log in to apply", "create an account")
                is_login_wall = has_pw or any(p in body_text for p in login_phrases)
            except Exception:
                pass

            report["status"] = "failed"
            report["attempt_state"] = "pre_submission"
            report["clicked_apply"] = False
            if is_login_wall:
                report["message"] = "External portal requires login/account sign-in (not submitted)."
            else:
                report["message"] = (
                    f"External ATS application not submitted (no final Submit button reached across "
                    f"{report['steps_completed']} step(s))."
                )
            logger.warning(f"Adaptive ATS: {report['message']}")

        return report

    # =========================================================================
    # FIELD DISCOVERY & ADAPTIVE QUESTION SOLVER
    # =========================================================================
    async def _adaptively_answer_visible_questions(
        self,
        is_dubai: bool = False,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Scan all visible interactive elements (text, textareas, selects, radio buttons)

        and match their prompts adaptively against Candidate Profile and Q&A Bank.
        """
        results = {"answered": [], "unknown": []}

        # 1. Textareas (often used for open-ended questions / cover pitches)
        textareas = await self.page.query_selector_all("textarea:visible")
        for ta in textareas:
            try:
                curr_val = (await ta.input_value() or "").strip()
                if curr_val:
                    continue  # Already filled

                ctx = await self._extract_element_context(ta)
                prompt = ctx["prompt"]
                if not prompt or is_non_answerable_question(prompt):
                    continue

                logger.info(f"Adaptive ATS: Detected open-ended question: '{prompt[:60]}...'")
                ans_details = self.profile_repo.get_answer_details(prompt, is_dubai=is_dubai)
                answer_text = ans_details.get("answer")

                if not ans_details.get("is_known"):
                    continue  # Never invent an applicant answer.


                await ta.fill(answer_text)
                results["answered"].append({"prompt": prompt, "answer": answer_text})
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling textarea: {e}")

        # 2. Text / Number Inputs (Custom question text inputs)
        inputs = await self.page.query_selector_all(
            "input[type='text']:visible, input[type='number']:visible, input:not([type]):visible"
        )
        for inp in inputs:
            try:
                curr_val = (await inp.input_value() or "").strip()
                if curr_val:
                    continue  # Already populated

                ctx = await self._extract_element_context(inp)
                prompt = ctx["prompt"]
                if not prompt or len(prompt) < 3 or is_non_answerable_question(prompt):
                    continue

                attr_blob = " ".join(
                    str(await inp.get_attribute(attr) or "")
                    for attr in ("name", "id", "placeholder", "class", "aria-label")
                ).lower()
                if any(tok in attr_blob for tok in ("captcha", "recaptcha", "hcaptcha", "turnstile")):
                    continue

                # Skip standard fields already handled by standard contact filler
                if any(k in prompt.lower() for k in ["first name", "last name", "full name", "email", "phone", "mobile"]):
                    continue

                ans_details = self.profile_repo.get_answer_details(prompt, is_dubai=is_dubai)
                answer_str = ans_details.get("answer", "")

                if answer_str:
                    logger.info(f"Adaptive ATS: Answering custom field '{prompt[:40]}' -> '{answer_str}'")
                    await inp.fill(str(answer_str))
                    results["answered"].append({"prompt": prompt, "answer": answer_str})
                else:
                    results["unknown"].append({"prompt": prompt, "element": "input"})
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling text input: {e}")

        # 3. Select Dropdowns (<select>)
        selects = await self.page.query_selector_all("select:visible")
        for sel in selects:
            try:
                ctx = await self._extract_element_context(sel)
                prompt = ctx["prompt"]
                options = await sel.query_selector_all("option")
                opt_texts = [(await o.inner_text()).strip() for o in options if (await o.inner_text()).strip()]

                if not prompt or not opt_texts or is_non_answerable_question(prompt):
                    continue

                ans_details = self.profile_repo.get_answer_details(prompt, choices=opt_texts, is_dubai=is_dubai)
                chosen_opt = ans_details.get("answer")

                # Find best matching option value
                matched_val = None
                for opt in options:
                    t = (await opt.inner_text()).strip()
                    v = await opt.get_attribute("value") or t
                    if chosen_opt and (chosen_opt.lower() in t.lower() or t.lower() in chosen_opt.lower()):
                        matched_val = v
                        break

                if matched_val:
                    logger.info(f"Adaptive ATS: Selecting dropdown option for '{prompt[:40]}' -> '{chosen_opt}'")
                    await sel.select_option(value=matched_val)
                    results["answered"].append({"prompt": prompt, "answer": chosen_opt})
                elif len(options) > 1:
                    # Select first non-empty option if default placeholder
                    default_v = await options[1].get_attribute("value") or (await options[1].inner_text()).strip()
                    await sel.select_option(value=default_v)
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling select: {e}")

        # 4. Radio Groups (input[type='radio'])
        radio_groups = await self._group_radio_buttons()
        for group_name, group_radios in radio_groups.items():
            try:
                # Check if group already has a checked option
                already_checked = False
                for r in group_radios:
                    if await r["element"].is_checked():
                        already_checked = True
                        break
                if already_checked:
                    continue

                prompt = group_radios[0]["prompt"]
                choices = [r["label"] for r in group_radios if r["label"]]

                ans_details = self.profile_repo.get_answer_details(prompt, choices=choices, is_dubai=is_dubai)
                target_choice = ans_details.get("answer", "")

                for r in group_radios:
                    lbl = r["label"]
                    if target_choice and (target_choice.lower() in lbl.lower() or lbl.lower() in target_choice.lower()):
                        await r["element"].check()
                        logger.info(f"Adaptive ATS: Checked radio '{lbl}' for '{prompt[:40]}'")
                        results["answered"].append({"prompt": prompt, "answer": lbl})
                        break
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling radio group: {e}")

        return results

    # =========================================================================
    # ELEMENT CONTEXT & METADATA EXTRACTION
    # =========================================================================
    async def _extract_element_context(self, el: ElementHandle) -> Dict[str, Any]:
        """Extract label, placeholder, aria-label, name, and parent container prompt text."""
        id_attr = await el.get_attribute("id") or ""
        name_attr = await el.get_attribute("name") or ""
        placeholder = await el.get_attribute("placeholder") or ""
        aria_label = await el.get_attribute("aria-label") or ""

        label_text = ""
        if id_attr:
            lbl = await self.page.query_selector(f"label[for='{id_attr}']")
            if lbl:
                label_text = (await lbl.inner_text()).strip()

        # Check ancestor label if direct label[for] wasn't found
        if not label_text:
            try:
                parent_lbl = await el.evaluate_handle("node => node.closest('label')")
                if parent_lbl:
                    label_text = (await parent_lbl.inner_text()).strip()
            except Exception:
                pass

        # Check fieldset or enclosing form-group container
        container_text = ""
        try:
            container = await el.evaluate_handle(
                "node => node.closest('.form-group, .field, fieldset, [class*=\"question\"], [class*=\"form-row\"]')"
            )
            if container:
                container_text = (await container.inner_text()).strip()
                # Take first line as header prompt
                container_text = container_text.split("\n")[0].strip()
        except Exception:
            pass

        # Synthesize prompt
        prompt = label_text or aria_label or placeholder or container_text or name_attr
        # Clean prompt
        prompt = re.sub(r"[\*\:]+", "", prompt).strip()

        return {
            "prompt": prompt,
            "id": id_attr,
            "name": name_attr,
            "placeholder": placeholder,
            "label": label_text,
        }

    async def _group_radio_buttons(self) -> Dict[str, List[Dict[str, Any]]]:
        """Group visible radio buttons by their name attribute or parent container."""
        radios = await self.page.query_selector_all("input[type='radio']:visible")
        groups: Dict[str, List[Dict[str, Any]]] = {}

        for r in radios:
            name = await r.get_attribute("name") or "unnamed_group"
            ctx = await self._extract_element_context(r)
            lbl = ctx["label"] or ctx["placeholder"] or ""
            prompt = ctx["prompt"]

            if name not in groups:
                groups[name] = []
            groups[name].append({"element": r, "label": lbl, "prompt": prompt})

        return groups

    # =========================================================================
    # STANDARD CONTACT FIELDS POPULATOR
    # =========================================================================
    async def _fill_standard_contact_fields(self, is_dubai: bool = False) -> List[str]:
        """Populate standard identity, contact, compensation, and social profile fields."""
        filled = []
        personal = self.personal
        full_name = personal.get("full_name", "")
        names = full_name.split(" ", 1)
        first_name = names[0]
        last_name = names[1] if len(names) > 1 else ""
        email = personal.get("email", "")
        phone = personal.get("phone", "")
        urls = self.candidate.get("urls", {})

        # 1. Full Name / First & Last Name
        if await self._fill_first([
            "input[name*='fullName' i]", "input[name='name' i]", "input#name",
            "input[placeholder*='Full Name' i]", "input[aria-label*='Full Name' i]"
        ], full_name):
            filled.append("full_name")
        else:
            if await self._fill_first(["input[name*='first' i]", "input#first_name", "input[placeholder*='First Name' i]"], first_name):
                filled.append("first_name")
            if await self._fill_first(["input[name*='last' i]", "input#last_name", "input[placeholder*='Last Name' i]"], last_name):
                filled.append("last_name")

        # 2. Email
        if await self._fill_first([
            "input[type='email']", "input[name*='email' i]", "input#email",
            "input[placeholder*='Email' i]"
        ], email):
            filled.append("email")

        # 3. Phone / Mobile
        if await self._fill_first([
            "input[type='tel']", "input[name*='phone' i]", "input[name*='mobile' i]",
            "input#phone", "input[placeholder*='Phone' i]"
        ], phone):
            filled.append("phone")

        # 4. URLs (LinkedIn, GitHub, Portfolio)
        if await self._fill_first(["input[name*='linkedin' i]", "input[placeholder*='LinkedIn' i]"], urls.get("linkedin", "")):
            filled.append("linkedin")
        if await self._fill_first(["input[name*='github' i]", "input[placeholder*='GitHub' i]"], urls.get("github", "")):
            filled.append("github")
        if await self._fill_first([
            "input[name*='portfolio' i]", "input[name*='website' i]",
            "input[placeholder*='Portfolio' i]", "input[placeholder*='Website' i]"
        ], urls.get("portfolio", "")):
            filled.append("portfolio")

        # 5. Location / Address / City
        loc_city = personal.get("current_location", "")
        await self._fill_first(["input[name*='city' i]", "input[placeholder*='City' i]"], loc_city)
        await self._fill_first(["input[name*='country' i]", "input[placeholder*='Country' i]"], personal.get("country", ""))

        # 6. Current Company & Notice Period
        await self._fill_first(["input[name*='company' i]", "input[placeholder*='Current Company' i]"], self.candidate.get("experience", {}).get("current_company", ""))
        await self._fill_first(["input[name*='notice' i]", "input[placeholder*='Notice Period' i]"], personal.get("notice_period", ""))

        # 7. Salary / Compensation
        salary_text = str(self.candidate.get("compensation", {}).get("dubai_expected_aed_monthly" if is_dubai else "expected_ctc_min_lpa", ""))
        await self._fill_first(["input[name*='salary' i]", "input[name*='ctc' i]", "input[placeholder*='Salary' i]"], salary_text)

        return filled

    # =========================================================================
    # REPEATABLE PORTAL FLOWS: LEVER, GREENHOUSE, SMARTRECRUITERS, ASHBY
    # =========================================================================
    async def _apply_lever_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized Lever application handler (jobs.lever.co/*)."""
        logger.info("Lever Flow: Engaging optimized form population...")
        await self._fill_standard_contact_fields(is_dubai=is_dubai)
        await self._upload_file(pdf_path)
        qa_rep = await self._adaptively_answer_visible_questions(is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes()

        submit_btn = await self.page.query_selector("button[data-qa='btn-submit'], button:has-text('Submit Application')")
        return await self._submit_and_verify(submit_btn, "lever", dry_run)

    async def _submit_and_verify(
        self,
        submit_btn: Any,
        portal_type: str,
        dry_run: bool,
    ) -> Dict[str, Any]:
        """Verify form readiness, guard against login walls/CAPTCHAs, and require submit evidence."""
        return await strict_post_submit_verify(self.page, submit_btn, portal_type, dry_run)

    async def _apply_greenhouse_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized Greenhouse application handler (boards.greenhouse.io/*)."""
        logger.info("Greenhouse Flow: Engaging optimized form population...")
        await self._fill_standard_contact_fields(is_dubai=is_dubai)
        await self._upload_file(pdf_path)
        qa_rep = await self._adaptively_answer_visible_questions(is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes()

        submit_btn = await self.page.query_selector("input#submit_app, button#submit_app, button:has-text('Submit Application')")
        return await self._submit_and_verify(submit_btn, "greenhouse", dry_run)

    async def _apply_smartrecruiters_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized SmartRecruiters application handler (smartrecruiters.com/*)."""
        logger.info("SmartRecruiters Flow: Engaging optimized form population...")
        submit_btn = await self.page.query_selector("button[data-qa='apply-submit'], button:has-text('Submit')")
        if not submit_btn:
            # SmartRecruiters / Zoho landing pages require clicking "I'm interested" before the form appears
            entry_btn = await self.page.query_selector(
                "a:has-text(\"I'm interested\"), button:has-text(\"I'm interested\"), [data-qa='apply-button']"
            )
            if entry_btn and await entry_btn.is_visible():
                await entry_btn.click()
                await asyncio.sleep(3)

        await self._fill_standard_contact_fields(is_dubai=is_dubai)
        await self._upload_file(pdf_path)
        await self._adaptively_answer_visible_questions(is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes()

        submit_btn = await self.page.query_selector("button[data-qa='apply-submit'], button:has-text('Submit')")
        return await self._submit_and_verify(submit_btn, "smartrecruiters", dry_run)

    async def _apply_ashby_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized Ashby application handler (jobs.ashbyhq.com/*)."""
        logger.info("Ashby Flow: Engaging optimized form population...")
        await self._fill_standard_contact_fields(is_dubai=is_dubai)
        await self._upload_file(pdf_path)
        await self._adaptively_answer_visible_questions(is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes()

        submit_btn = await self.page.query_selector("button[type='submit']:has-text('Submit')")
        return await self._submit_and_verify(submit_btn, "ashby", dry_run)

    # =========================================================================
    # HELPER ACTIONS: FILE UPLOAD, CHECKBOXES, BUTTONS
    # =========================================================================
    async def _upload_file(self, pdf_path: Path) -> bool:
        """Locate file upload input and attach candidate PDF resume."""
        persistent_path = ProfileRepository.get_persistent_resume_path()
        target_path = pdf_path if (pdf_path and pdf_path.exists()) else persistent_path
        if not target_path or not target_path.exists():
            if persistent_path and persistent_path.exists():
                target_path = persistent_path
            else:
                logger.error(f"Cannot upload resume; PDF not found at {pdf_path}")
                return False

        logger.info(f"Adaptive ATS: Attaching PDF resume: {target_path.name}")
        try:
            file_input = await self.page.wait_for_selector(
                "input[type='file'], input[name*='resume' i], input#resume, [data-qa='resume-upload']",
                timeout=8000,
            )
            if file_input:
                await file_input.set_input_files(str(target_path))
                logger.info(f"Adaptive ATS: Successfully uploaded resume ({target_path.name}).")
                await asyncio.sleep(1.5)
                return True
        except Exception as e:
            logger.debug(f"Adaptive ATS: File input wait timeout or not found: {e}")
        return False

    async def _accept_all_consent_checkboxes(self) -> None:
        """Check all visible privacy, data consent, and terms of service checkboxes."""
        try:
            checkboxes = await self.page.query_selector_all("input[type='checkbox']:visible")
            for cb in checkboxes:
                try:
                    if not await cb.is_checked():
                        await cb.check()
                except Exception:
                    pass
        except Exception:
            pass

    async def _find_submit_button(self) -> Optional[ElementHandle]:
        """Locate final submission button on current step."""
        selectors = [
            "button[type='submit']:has-text('Submit Application')",
            "button:has-text('Submit Application')",
            "button[type='submit']:has-text('Submit')",
            "input[type='submit'][value*='Submit Application' i]",
            "input[type='submit'][value*='Submit' i]",
            "[data-automation-id='bottom-navigation-submit-button']",
            "button#submit_app",
            "button:has-text('Send Application')",
        ]
        for sel in selectors:
            try:
                el = await self.page.query_selector(sel)
                if el and await el.is_visible():
                    return el
            except Exception:
                pass
        return None

    async def _find_next_button(self) -> Optional[ElementHandle]:
        """Locate step progression button in multi-step application wizards."""
        selectors = [
            "button:has-text('Save & Continue')",
            "button:has-text('Save and Continue')",
            "button:has-text('Next Step')",
            "button:has-text('Next')",
            "button:has-text('Continue')",
            "button:has-text('Proceed')",
            "button:has-text('Review Application')",
            "[data-automation-id='bottom-navigation-next-button']",
            "a:has-text('Next')",
            "input[type='button'][value*='Next' i]",
        ]
        for sel in selectors:
            try:
                el = await self.page.query_selector(sel)
                if el and await el.is_visible():
                    return el
            except Exception:
                pass
        return None

    async def _fill_first(self, selectors: List[str], value: str) -> bool:
        """Helper to fill the first matching visible selector."""
        if not value:
            return False
        for selector in selectors:
            try:
                el = await self.page.query_selector(selector)
                if el and await el.is_visible():
                    await el.fill(value)
                    return True
            except Exception:
                pass
        return False

    # Backwards-compatibility aliases for legacy CustomATSEngine calls
    async def fill_lever_application(self, pdf_path: Path, is_dubai: bool = False) -> bool:
        res = await self._apply_lever_flow(pdf_path, is_dubai=is_dubai, dry_run=True)
        return res["status"] in ("applied",)

    async def fill_greenhouse_application(self, pdf_path: Path, is_dubai: bool = False) -> bool:
        res = await self._apply_greenhouse_flow(pdf_path, is_dubai=is_dubai, dry_run=True)
        return res["status"] in ("applied",)

    async def fill_universal_application(self, pdf_path: Path, is_dubai: bool = False) -> Dict[str, Any]:
        return await self._execute_universal_multistep_flow(pdf_path, is_dubai=is_dubai, dry_run=True, max_steps=4)


# Backward-compatible alias
CustomATSEngine = AdaptiveExternalApplyEngine
