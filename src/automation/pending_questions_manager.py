from src.core.user_context import UserPath
import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.settings import settings
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository


_NON_ANSWERABLE_PATTERNS = (
    re.compile(r"\bcaptcha\b", re.IGNORECASE),
    re.compile(r"\brecaptcha\b", re.IGNORECASE),
    re.compile(r"\bhcaptcha\b", re.IGNORECASE),
    re.compile(r"\bturnstile\b", re.IGNORECASE),
    re.compile(r"\bsecurity\s+code\b", re.IGNORECASE),
    re.compile(r"\bverification\s+code\b", re.IGNORECASE),
    re.compile(r"\benter\s+(?:the\s+)?(?:code|characters|captcha|otp)\b", re.IGNORECASE),
    re.compile(r"\btype\s+(?:the\s+)?(?:characters|code)\b", re.IGNORECASE),
    re.compile(r"\bhuman\s+verification\b", re.IGNORECASE),
    re.compile(r"\bi\s+am\s+not\s+a\s+robot\b", re.IGNORECASE),
    re.compile(r"\bare\s+you\s+(?:a\s+)?(?:human|robot)\b", re.IGNORECASE),
    re.compile(r"\bone[- ]time\s+password\b", re.IGNORECASE),
    re.compile(r"\botp\b", re.IGNORECASE),
)

_NON_ANSWERABLE_EXACT = frozenset({
    "keywords",
    "keyword",
    "search",
    "search jobs",
    "search by",
})


def is_non_answerable_question(question: Optional[str]) -> bool:
    """Return True for anti-bot challenges (CAPTCHA/OTP) and search chrome that should never be queued."""
    text = (question or "").strip()
    if not text:
        return True
    normalized = re.sub(r"[\s:*?]+$", "", text.lower()).strip()
    if normalized in _NON_ANSWERABLE_EXACT:
        return True
    return any(pattern.search(text) for pattern in _NON_ANSWERABLE_PATTERNS)


class PendingQuestionsManager:
    """Manages screening questions that could not be confidently answered by the Profile Repository.

    Prompts the candidate for input and coordinates auto-apply re-execution once resolved.
    """

    FILE_PATH = UserPath("DATA_DIR", "pending_questions.json")

    def __init__(self):
        self._ensure_file()

    def _ensure_file(self) -> None:
        if not self.FILE_PATH.exists():
            from src.core.json_store import write_json_atomic
            write_json_atomic(self.FILE_PATH, {}, indent=2)

    def load_pending(self) -> Dict[str, Dict[str, Any]]:
        from src.core.db.store import load_pending_questions
        from src.core.user_context import user_id
        raw = load_pending_questions(user_id())
        return {
            jid: entry
            for jid, entry in (raw or {}).items()
            if isinstance(entry, dict) and not is_non_answerable_question(entry.get("question"))
        }

    def _sync_mirror_from_sqlite(self, uid: str) -> None:
        """Best-effort non-authoritative JSON mirror synced strictly from SQLite."""
        try:
            from src.core.db.store import load_pending_questions
            from src.core.json_store import write_json_atomic
            write_json_atomic(self.FILE_PATH, load_pending_questions(uid), indent=2)
        except Exception as exc:
            logger.debug(f"Non-authoritative pending_questions.json mirror sync skipped: {exc}")

    def save_pending(self, data: Dict[str, Dict[str, Any]]) -> None:
        from src.core.db.store import upsert_pending_question
        from src.core.user_context import user_id
        uid = user_id()
        for jid, entry in (data or {}).items():
            if isinstance(entry, dict):
                upsert_pending_question(uid, str(jid), entry)
        self._sync_mirror_from_sqlite(uid)

    def add_pending_question(
        self,
        job_id: str,
        title: str,
        company: str,
        url: str,
        location: str,
        question: str,
        choices: Optional[List[str]] = None,
        proof_screenshot: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record an unanswered screening question requiring candidate input."""
        if is_non_answerable_question(question):
            logger.info(
                f"Ignoring non-answerable prompt for [{title} @ {company}]: '{question}'"
            )
            return {
                "job_id": job_id,
                "question": question,
                "status": "ignored_non_answerable",
            }
        from src.core.db.store import load_pending_questions, upsert_pending_question
        from src.core.user_context import user_id
        uid = user_id()
        entry = {
            "job_id": job_id,
            "title": title,
            "company": company,
            "url": url,
            "location": location,
            "question": question,
            "choices": choices or [],
            "question_type": "choice" if choices else "text",
            "proof_screenshot": proof_screenshot,
            "status": "pending_candidate_answer",
            "detected_at": datetime.now().isoformat(),
        }
        upsert_pending_question(uid, job_id, entry)
        self._sync_mirror_from_sqlite(uid)
        if job_id not in load_pending_questions(uid):
            return {"job_id": job_id, "question": question, "status": "ignored_already_applied"}
        logger.info(
            f"Logged unanswered screening question for [{title} @ {company}]: '{question}' (Choices: {choices})"
        )
        return entry

    def remove_pending(self, job_id: str) -> bool:
        """Remove a question from pending once answered."""
        from src.core.db.store import delete_pending_question
        from src.core.user_context import user_id
        uid = user_id()
        removed_db = delete_pending_question(uid, job_id)
        self._sync_mirror_from_sqlite(uid)
        if removed_db:
            logger.info(f"Removed job [{job_id}] from pending questions queue.")
        return removed_db

    async def resolve_and_reapply(
        self,
        job_id: str,
        question: str,
        answer: str,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Save candidate answer to profile repository and immediately re-trigger auto-apply."""
        logger.info(f"Resolving pending question for job [{job_id}]: '{question}' -> '{answer}'")
        repo = ProfileRepository()
        repo.add_qa_answer(question, answer)

        pending = self.load_pending()
        job_info = pending.get(job_id, {})
        if str(job_info.get("status") or "").lower() == "needs_review":
            return {
                "status": "uncertain",
                "message": "This job is marked Needs Review after an unconfirmed submission and cannot be retried automatically.",
            }
        job_url = job_info.get("url")
        job_location = job_info.get("location", "Pune, India")

        # Import apply engine and safe executor dynamically to prevent circular imports
        from src.automation.browser_factory import safe_playwright_exec
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        scraper = NaukriJobScraper()
        ledger = scraper.load_applied_ledger()

        if not job_url:
            # Fallback to ledger
            job_url = ledger.get(job_id, {}).get("url")

        if not job_url:
            return {"status": "error", "message": f"Job URL not found for ID: {job_id}"}

        import uuid as _uuid
        from src.core.db.store import (
            claim_specific_job,
            classify_job_block_status,
            complete_job_lease,
            load_portal_quota_state,
            mark_portal_quota_notified,
            set_portal_quota_blocked,
            upsert_pending_question,
        )
        from src.core.user_context import user_id as _user_id
        uid = _user_id()
        if not dry_run:
            q_state = load_portal_quota_state(uid, "naukri")
            if q_state.get("blocked"):
                if not q_state.get("notified"):
                    logger.warning(f"[RESOLVE-REAPPLY] Naukri daily quota blocked for {uid}: {q_state.get('message')}")
                    mark_portal_quota_notified(uid, "naukri")
                return {
                    "status": "quota_blocked",
                    "quota_blocked": True,
                    "message": q_state.get("message") or "Naukri daily application quota is currently blocked (answer saved).",
                    "answer_saved": answer,
                }
        worker_id = f"resolve_question:{_uuid.uuid4().hex[:8]}"
        claim = claim_specific_job(
            uid,
            job_id,
            worker_id=worker_id,
            lease_seconds=300,
            portal="naukri",
            source_workflow="resolve_question",
            payload={**job_info, "job_id": job_id, "url": job_url, "location": job_location},
            dry_run=dry_run,
        )
        if claim is None:
            block_status, block_message = classify_job_block_status(uid, job_id, dry_run=dry_run)
            if block_status == "already_applied":
                self.remove_pending(job_id)
            return {
                "status": block_status,
                "message": block_message,
            }

        # Execute re-application via Windows-safe Proactor loop
        async def _reapply_job(target_url: str, target_loc: str, is_dry: bool):
            apply_engine = NaukriAutoApplyEngine(headless=True, dry_run=is_dry)
            return await apply_engine.apply_to_job(
                job_url=target_url,
                location=target_loc,
                dry_run=is_dry,
                job_info={**job_info, "job_id": job_id, "url": target_url, "location": target_loc},
            )

        from src.automation.apply_cycle_helper import LeaseLostError, run_with_lease_heartbeat
        from src.automation.submission_state import (
            ATTEMPT_CONFIRMED,
            ATTEMPT_SUBMITTED_UNCONFIRMED,
            ATTEMPT_UNKNOWN,
            classify_attempt_state,
            classify_outcome,
            should_requeue_on_shutdown,
        )
        from src.core.locks import is_shutting_down, register_active_worker, unregister_active_worker

        register_active_worker()
        try:
            try:
                app_res = await run_with_lease_heartbeat(
                    uid=uid,
                    queue_id=claim["queue_id"],
                    worker_id=worker_id,
                    coro=safe_playwright_exec(_reapply_job, job_url, job_location, dry_run),
                    lease_seconds=300,
                    heartbeat_interval=60.0,
                )
            except LeaseLostError as exc:
                return {"status": "uncertain", "message": str(exc)}
            except asyncio.CancelledError:
                complete_job_lease(
                    uid,
                    claim["queue_id"],
                    worker_id,
                    "uncertain",
                    error_message="Re-apply cancelled mid-flight; status uncertain until reconciled.",
                    dry_run=dry_run,
                    applied_at=datetime.now().isoformat(),
                    path="interrupted",
                    attempt_state=ATTEMPT_SUBMITTED_UNCONFIRMED,
                )
                upsert_pending_question(uid, job_id, {**job_info, "job_id": job_id, "status": "needs_review"})
                raise
            except Exception as exc:
                if (is_shutting_down() or "cannot schedule new futures after shutdown" in str(exc).lower()) and (not dry_run):
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "uncertain",
                        error_message=f"Re-apply interrupted during shutdown: {exc}",
                        dry_run=dry_run,
                        applied_at=datetime.now().isoformat(),
                        path="interrupted",
                        attempt_state=ATTEMPT_SUBMITTED_UNCONFIRMED,
                    )
                    upsert_pending_question(uid, job_id, {**job_info, "job_id": job_id, "status": "needs_review"})
                    return {"status": "uncertain", "uncertain": True, "message": str(exc)}
                complete_job_lease(uid, claim["queue_id"], worker_id, "failed", error_message=str(exc))
                raise

            attempt_state = classify_attempt_state(app_res)
            res_status = app_res.get("status", "applied")
            if app_res.get("quota_blocked") or res_status == "quota_blocked":
                set_portal_quota_blocked(
                    uid,
                    "naukri",
                    reason=str(app_res.get("error_type") or "daily_quota_expired"),
                    workflow="resolve_question",
                    message=str(app_res.get("message") or "Naukri daily application quota exhausted."),
                )
                if attempt_state == "pre_submission":
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "queued",
                        error_message="Deferred on Naukri daily quota limit (unsubmitted).",
                        requeue_on_shutdown=True,
                    )
                    return {
                        "status": "quota_blocked",
                        "quota_blocked": True,
                        "job_id": job_id,
                        "answer_saved": answer,
                        "message": app_res.get("message") or "Naukri daily quota exhausted (answer saved).",
                    }
            if should_requeue_on_shutdown(app_res, is_shutdown=is_shutting_down()):
                complete_job_lease(
                    uid,
                    claim["queue_id"],
                    worker_id,
                    "queued",
                    error_message="Deferred cleanly during server shutdown (pre-submission).",
                    requeue_on_shutdown=True,
                )
                return {"status": "deferred_shutdown", "job_id": job_id, "message": "Re-apply deferred cleanly during shutdown."}

            # Update ledger transactionally using centralized outcome classification
            final_status, q_status, err_msg, attempt_state = classify_outcome(
                app_res, dry_run=dry_run, is_shutdown=is_shutting_down()
            )
            is_uncertain = final_status == "uncertain"

            entry = {
                "job_id": job_id,
                "title": job_info.get("title") or ledger.get(job_id, {}).get("title", "GenAI Position"),
                "company": job_info.get("company") or ledger.get(job_id, {}).get("company", "Target Company"),
                "url": job_url,
                "location": job_location,
                "applied_at": datetime.now().isoformat(),
                "path": app_res.get("path", "path_2_in_app_questionnaire"),
                "status": final_status,
                "error_message": err_msg,
                "dry_run": dry_run,
                "proof_screenshot": app_res.get("proof_screenshot"),
                "message": app_res.get("message") or err_msg,
                "attempt_state": attempt_state,
            }
            if is_uncertain:
                entry["uncertain"] = True
            complete_job_lease(
                uid,
                claim["queue_id"],
                worker_id,
                q_status,
                error_message=err_msg,
                dry_run=dry_run,
                applied_at=entry["applied_at"],
                proof_screenshot=entry.get("proof_screenshot"),
                path=entry.get("path"),
                attempt_state=attempt_state,
            )
            scraper._record_ledger_entry(job_id, entry)

            # Remove from pending only when confirmed applied or listing has no active Apply button
            msg_lower = str(app_res.get("message") or "").lower()
            no_longer_actionable = (
                "could not identify an active apply button" in msg_lower
                or "already applied" in msg_lower
                or "already submitted" in msg_lower
            )
            if (not is_uncertain and final_status in ["applied", "applied_successfully", "dry_run_verified"]) or no_longer_actionable:
                self.remove_pending(job_id)
            elif is_uncertain:
                upsert_pending_question(
                    uid,
                    job_id,
                    {
                        **job_info,
                        "job_id": job_id,
                        "status": "needs_review",
                        "attempt_state": attempt_state,
                        "proof_screenshot": entry.get("proof_screenshot") or job_info.get("proof_screenshot"),
                    },
                )
                self._sync_mirror_from_sqlite(uid)
                return {
                    "status": "uncertain",
                    "job_id": job_id,
                    "answer_saved": answer,
                    "application_result": app_res,
                    "message": err_msg or entry.get("message") or "Submission status unverified; marked Needs Review.",
                }

            return {
                "status": "resolved_and_applied",
                "job_id": job_id,
                "answer_saved": answer,
                "application_result": app_res,
            }
        finally:
            unregister_active_worker()
