"""Shared leased apply-cycle helpers for primary and secondary portal scrapers."""
import asyncio
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid

from src.core.db.store import (
    claim_specific_job,
    complete_job_lease,
    enqueue_job,
    load_portal_quota_state,
    renew_job_lease,
    set_portal_quota_blocked,
)
from src.core.json_store import update_json_atomic
from src.core.locks import is_shutting_down, register_active_worker, unregister_active_worker
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository
from src.core.user_context import user_id as get_user_id


def mirror_ledger_entry_best_effort(ledger_path: Path, job_id: str, entry: Dict[str, Any]) -> None:
    """Write non-authoritative JSON ledger mirror without failing the SQLite transaction."""
    try:
        def _mutator(cur: Dict[str, Any]) -> Dict[str, Any]:
            existing = cur.get(job_id, {})
            if existing.get("uncertain") or existing.get("status") == "uncertain":
                return cur
            if (not bool(existing.get("dry_run", True))) and existing.get("status") in ("applied", "submitted"):
                if bool(entry.get("dry_run", True)) or entry.get("status") not in ("applied", "submitted"):
                    return cur
            return {**cur, job_id: entry}

        update_json_atomic(ledger_path, _mutator)
    except Exception as exc:
        logger.warning(f"[JSON-MIRROR] Non-authoritative export failed for {job_id}: {exc}")


def filter_unapplied_jobs(
    scraped_jobs: List[Dict[str, Any]],
    ledger: Dict[str, Dict[str, Any]],
    dry_run: bool,
    excluded_companies: Optional[List[str]],
    portal_label: str = "Portal",
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Filter scraped jobs against SQLite ledger while separating dry-run and live states."""
    unapplied: List[Dict[str, Any]] = []
    excluded_skipped = 0
    already_applied = 0

    for j in scraped_jobs:
        jid = j["job_id"]
        if jid in ledger:
            entry = ledger[jid]
            status = entry.get("status", "")
            entry_dry = bool(entry.get("dry_run", True))

            if entry.get("uncertain") or status == "uncertain":
                already_applied += 1
                continue

            if status in ("applied", "submitted", "dry_run_verified"):
                # Live submissions always block; dry-run records only block another dry-run.
                if (not entry_dry) and status in ("applied", "submitted"):
                    already_applied += 1
                    continue
                if entry_dry and dry_run:
                    already_applied += 1
                    continue
                j["retry_count"] = 0
            elif status in ("failed", "error"):
                retry_count = int(entry.get("retry_count", 0) or 0)
                if retry_count >= 3:
                    already_applied += 1
                    continue
                j["retry_count"] = retry_count
            else:
                already_applied += 1
                continue

        if excluded_companies and ProfileRepository.is_company_excluded(j.get("company", ""), excluded_companies):
            excluded_skipped += 1
            logger.info(f"[{portal_label} EXCLUDED] Skipping '{j.get('title')}' @ '{j.get('company')}'")
            continue

        unapplied.append(j)

    return unapplied, already_applied, excluded_skipped


class LeaseLostError(RuntimeError):
    """Raised when an active worker loses ownership of its job lease mid-execution."""


async def run_with_lease_heartbeat(
    *,
    uid: str,
    queue_id: int,
    worker_id: str,
    coro: Awaitable[Dict[str, Any]],
    lease_seconds: int = 300,
    heartbeat_interval: float = 60.0,
) -> Dict[str, Any]:
    """Run an application coroutine while periodically renewing its job-level lease.

    If renewal fails (for example, the lease expired or another worker took over),
    the in-flight task is cancelled and LeaseLostError is raised so the job is flagged
    uncertain rather than falsely marked applied.
    """
    work_task = asyncio.create_task(coro)
    lost_event = asyncio.Event()

    async def _heartbeat() -> None:
        while not work_task.done():
            await asyncio.sleep(heartbeat_interval)
            if work_task.done():
                break
            if not renew_job_lease(uid, queue_id, worker_id, lease_seconds=lease_seconds):
                lost_event.set()
                work_task.cancel()
                return

    hb_task = asyncio.create_task(_heartbeat())
    try:
        return await work_task
    except asyncio.CancelledError:
        if lost_event.is_set():
            raise LeaseLostError(
                "Job lease lost or expired before completion; status marked uncertain."
            )
        raise
    finally:
        if not work_task.done():
            work_task.cancel()
            try:
                await work_task
            except (asyncio.CancelledError, Exception):
                pass
        if not hb_task.done():
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass


class LiveAttemptBudget:
    """One sequential live workflow. Never cancel a submission to meet a deadline."""

    def __init__(self, limit: int, *, supervised=False):
        self.supervised = supervised
        self.limit = max(0, limit)
        self.inspection_limit = min(5 * self.limit, self.limit + 25)
        self.deadline = time.monotonic() + 900
        self.inspected = self.attempted = 0
        self.skipped = Counter()
        self.outcomes = Counter()
        self.stop_reason = None

    def stopped(self):
        if not self.stop_reason:
            if self.attempted >= self.limit:
                self.stop_reason = "attempt_limit"
            elif self.inspected >= self.inspection_limit:
                self.stop_reason = "inspection_limit"
            elif time.monotonic() >= self.deadline:
                self.stop_reason = "time_limit"
        return bool(self.stop_reason)

    def reserve(self):
        # Reserve before invoking browser work. Missing evidence cannot free a slot.
        self.inspected += 1
        self.attempted += 1

    def finish(self, result, status):
        reason = result.get("path") or result.get("error_type") or status
        pre_click = (
            result.get("clicked_apply") is False
            and not result.get("apply_click_started")
            and result.get("attempt_state") == "pre_submission"
            and not result.get("uncertain")
        )
        if status in ("skipped", "expired") or result.get("status") == "already_applied":
            self.skipped[reason] += 1
            if pre_click:
                self.attempted -= 1
        else:
            self.outcomes[status] += 1
            if pre_click and status in ("failed", "quota_blocked", "shutdown"):
                self.attempted -= 1
        if reason == "auth_required":
            self.stop_reason = reason
        if self.supervised:
            if status == "uncertain":
                self.stop_reason = "uncertain"
            elif result.get("error_type") in ("session_expired", "access_denied", "challenge",
                                               "invalid_response", "auth_unverified", "rate_limited"):
                self.stop_reason = "auth_required"
            elif reason in ("identity_mismatch", "redirect_mismatch", "external_unverified",
                            "missing_company_metadata", "ambiguous_company_metadata", "integrity_error"):
                self.stop_reason = "integrity_error"
            elif status == "failed" and not self.stop_reason:
                self.stop_reason = "failed"

    def report(self):
        return {
            "inspected": self.inspected,
            "inspection_limit": self.inspection_limit,
            "attempt_limit": self.limit,
            "attempted": self.attempted,
            "skipped_by_reason": dict(self.skipped),
            "applied": self.outcomes["applied"],
            "pending": self.outcomes["needs_user_answer"],
            "uncertain": self.outcomes["uncertain"],
            "failed": self.outcomes["failed"],
            "stop_reason": self.stop_reason or "exhausted",
        }


async def execute_leased_apply_cycle(
    *,
    apply_queue: List[Dict[str, Any]],
    ledger: Dict[str, Dict[str, Any]],
    portal: str,
    source_workflow: str,
    dry_run: bool,
    excluded_companies: Optional[List[str]],
    apply_fn: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
    record_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    delay_seconds: float = 4.0,
    portal_label: Optional[str] = None,
    bypass_quota_guard: bool = False,
    budget: Optional[LiveAttemptBudget] = None,
    integrity_check: Optional[Callable[[], bool]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Enqueue, claim job-level leases, run apply_fn, and release leases safely."""
    uid = get_user_id()
    worker_id = f"{source_workflow}:{uuid.uuid4().hex[:8]}"
    label = portal_label or portal.capitalize()
    applied_results: List[Dict[str, Any]] = []
    seen_this_run: set[str] = set()

    register_active_worker()
    try:
        for idx, job in enumerate(apply_queue):
            if budget and budget.stopped():
                break
            if budget and budget.supervised and (not integrity_check or not integrity_check()):
                budget.stop_reason = "integrity_error"
                break
            if is_shutting_down():
                if budget:
                    budget.stop_reason = "shutdown"
                logger.info(f"[{label} SHUTDOWN] Server shutting down; stopping before claiming job {job.get('job_id')}.")
                break
            if portal == "naukri":
                from src.automation.naukri_scraper import NaukriJobScraper
                pre_health = NaukriJobScraper.check_session_health()
                if pre_health.get("reason") == "access_denied":
                    logger.warning(f"[{label} AUTH-STOP] Stopping batch loop: {pre_health.get('message')}")
                    if budget:
                        budget.stop_reason = "auth_required"
                    break
            if (not dry_run) and (not bypass_quota_guard) and load_portal_quota_state(uid, portal).get("blocked"):
                if budget:
                    budget.stop_reason = "quota_blocked"
                logger.warning(f"[{label} QUOTA-STOP] Portal '{portal}' daily quota is blocked; stopping before claiming {job.get('job_id')}.")
                break

            jid = job["job_id"]
            if excluded_companies and ProfileRepository.is_company_excluded(job.get("company", ""), excluded_companies):
                if budget:
                    budget.skipped["excluded_company"] += 1
                continue
            if jid in seen_this_run:
                if budget:
                    budget.skipped["duplicate"] += 1
                continue
            seen_this_run.add(jid)

            if not budget:
                enqueue_job(
                    uid,
                    jid,
                    portal=portal,
                    source_workflow=source_workflow,
                    payload=job,
                    priority=10 if source_workflow == "batch_apply" else 0,
                    dry_run=dry_run,
                    allow_live_promotion=not dry_run,
                )
            claim = claim_specific_job(
                uid,
                jid,
                worker_id=worker_id,
                lease_seconds=300,
                portal=portal,
                source_workflow=source_workflow,
                payload=job,
                dry_run=dry_run,
                allow_live_promotion=not dry_run,
                require_queued=budget is not None,
                supervised=bool(budget and budget.supervised),
            )
            if claim is None:
                if budget:
                    budget.skipped["leased_or_blocked"] += 1
                logger.info(f"[{label} LEASE-SKIP] Job {jid} is currently leased or blocked.")
                continue

            # A contended SQLite claim can itself take us past the deadline.
            if budget and (budget.stopped() or is_shutting_down()):
                budget.stop_reason = budget.stop_reason or "shutdown"
                complete_job_lease(uid, claim["queue_id"], worker_id, "queued",
                                   requeue_on_shutdown=True)
                break

            prev_retry = int(ledger.get(jid, {}).get("retry_count", job.get("retry_count", 0)) or 0)
            logger.info(f"[{label} {idx + 1}/{len(apply_queue)}] Applying: {job.get('title')} @ {job.get('company')}")

            lease_closed = False
            if budget:
                budget.reserve()
            try:
                res = await run_with_lease_heartbeat(
                    uid=uid,
                    queue_id=claim["queue_id"],
                    worker_id=worker_id,
                    coro=apply_fn(job),
                    lease_seconds=300,
                    heartbeat_interval=60.0,
                )
                from src.automation.submission_state import (
                    ATTEMPT_CONFIRMED,
                    ATTEMPT_PRE_SUBMISSION,
                    ATTEMPT_SUBMITTED_UNCONFIRMED,
                    ATTEMPT_UNKNOWN,
                    classify_attempt_state,
                    classify_outcome,
                    should_requeue_on_shutdown,
                )

                res_status = res.get("status", "failed")
                raw_msg = str(res.get("message") or "")
                attempt_state = classify_attempt_state(res)

                if res.get("quota_blocked") or res_status == "quota_blocked":
                    if budget:
                        budget.finish(res, "quota_blocked" if attempt_state == ATTEMPT_PRE_SUBMISSION else "uncertain")
                        budget.stop_reason = "quota_blocked"
                    set_portal_quota_blocked(
                        uid,
                        portal,
                        reason=str(res.get("error_type") or "daily_quota_expired"),
                        workflow=source_workflow,
                        message=raw_msg or "Portal daily application quota exhausted.",
                    )
                    if attempt_state == ATTEMPT_PRE_SUBMISSION:
                        logger.warning(f"[{label} QUOTA-BLOCK] {jid} rejected by portal daily quota (unsubmitted); preserving queue & history.")
                        complete_job_lease(
                            uid,
                            claim["queue_id"],
                            worker_id,
                            "queued",
                            error_message=raw_msg or "Deferred cleanly on portal daily quota limit (unsubmitted).",
                            requeue_on_shutdown=True,
                        )
                    else:
                        logger.warning(f"[{label} QUOTA-BLOCK] {jid} hit quota with ambiguous post-click state; marking uncertain.")
                        complete_job_lease(
                            uid,
                            claim["queue_id"],
                            worker_id,
                            "uncertain",
                            error_message=raw_msg or "Portal daily quota observed after click; status uncertain.",
                            dry_run=dry_run,
                            applied_at=datetime.now().isoformat(),
                            proof_screenshot=res.get("proof_screenshot"),
                            path=res.get("path", "quota_blocked"),
                            attempt_state=attempt_state,
                        )
                        unc_entry = {
                            **job,
                            "applied_at": datetime.now().isoformat(),
                            "path": res.get("path", "quota_blocked"),
                            "status": "uncertain",
                            "uncertain": True,
                            "retry_count": prev_retry,
                            "error_message": raw_msg,
                            "dry_run": dry_run,
                            "proof_screenshot": res.get("proof_screenshot"),
                            "message": raw_msg,
                            "attempt_state": attempt_state,
                        }
                        ledger = record_fn(jid, unc_entry)
                    lease_closed = True
                    applied_results.append({"job": job, "result": res})
                    break

                # Preserve confirmed applied and uncertain outcomes even if shutdown started mid-flight;
                # only requeue provably unsubmitted pre-submission failures during shutdown.
                if should_requeue_on_shutdown(res, is_shutdown=is_shutting_down()):
                    if budget:
                        budget.finish(res, "shutdown")
                        budget.stop_reason = "shutdown"
                    logger.warning(f"[{label} SHUTDOWN] Executor shut down before {jid} submitted (pre_submission); preserving queue & history.")
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "queued",
                        error_message="Deferred cleanly during server shutdown (pre-submission).",
                        requeue_on_shutdown=True,
                    )
                    lease_closed = True
                    break

                status, q_status, err_msg, attempt_state = classify_outcome(
                    res, dry_run=dry_run, is_shutdown=is_shutting_down()
                )
                proven_no_reach = (
                    res.get("clicked_apply") is False
                    and res.get("naukri_reached") is False
                    and not res.get("apply_click_started")
                    and attempt_state == ATTEMPT_PRE_SUBMISSION
                )
                unclear_reach_or_click = (
                    status == "failed"
                    and attempt_state != ATTEMPT_PRE_SUBMISSION
                    and (res.get("clicked_apply") is None or res.get("naukri_reached") is None)
                )
                if unclear_reach_or_click:
                    status = "uncertain"
                    q_status = "uncertain"
                    attempt_state = ATTEMPT_UNKNOWN
                    err_msg = err_msg or "Unclear whether Apply was clicked or portal was reached; marked uncertain."

                if status == "failed" and str(res.get("status") or "").lower() in ("failed", "error"):
                    if proven_no_reach:
                        new_retry = prev_retry
                    else:
                        new_retry = prev_retry + 1
                else:
                    new_retry = prev_retry

                entry = {
                    **job,
                    "applied_at": datetime.now().isoformat(),
                    "path": res.get("path", "path_3_external_ats"),
                    "status": status,
                    "retry_count": new_retry,
                    "error_message": err_msg,
                    "dry_run": dry_run,
                    "proof_screenshot": res.get("proof_screenshot"),
                    "message": res.get("message") or err_msg,
                    "attempt_state": attempt_state,
                }
                if status == "uncertain":
                    entry["uncertain"] = True

                closed = complete_job_lease(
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
                    application_entry=entry if budget else None,
                )
                if budget and not closed:
                    raise LeaseLostError("Job lease expired before outcome persistence")
                lease_closed = True
                ledger = record_fn(jid, entry)
                if budget and status == "uncertain":
                    res = {**res, "status": status, "uncertain": True}
                applied_results.append({"job": job, "result": res})

                if budget:
                    budget.finish(res, status)
                    if budget.supervised and not integrity_check():
                        budget.stop_reason = "integrity_error"
                    if budget.stopped():
                        break
                if (
                    res.get("error_type") in ("access_denied", "session_expired", "challenge", "rate_limited")
                    or res.get("path") == "auth_required"
                    or "403" in str(res.get("message") or "").lower()
                    or "denied access" in str(res.get("message") or "").lower()
                ):
                    logger.warning(f"[{label} AUTH-STOP] Stopping remaining batch loop after portal access/auth failure.")
                    if budget:
                        budget.stop_reason = "auth_required"
                    break
                if is_shutting_down():
                    if budget:
                        budget.stop_reason = "shutdown"
                    break
                if idx < len(apply_queue) - 1 and delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
            except LeaseLostError as exc:
                if budget:
                    budget.outcomes["uncertain"] += 1
                    budget.stop_reason = "lease_lost"
                logger.warning(f"[{label}] {exc} (job={jid})")
                lost_entry = {
                    **job,
                    "applied_at": datetime.now().isoformat(),
                    "path": "interrupted",
                    "status": "uncertain",
                    "uncertain": True,
                    "retry_count": prev_retry,
                    "error_message": str(exc),
                    "dry_run": dry_run,
                    "message": str(exc),
                }
                # Never overwrite a new live lease owner's result.
                if not budget:
                    ledger = record_fn(jid, lost_entry)
                applied_results.append({"job": job, "result": {"status": "uncertain", "uncertain": True, "message": str(exc)}})
            except asyncio.CancelledError:
                # Never auto-retry an interrupted submission; mark uncertain until reconciled.
                cancel_msg = "Task cancelled mid-application; status uncertain until reconciled."
                cancel_ts = datetime.now().isoformat()
                if not lease_closed:
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "uncertain",
                        error_message=cancel_msg,
                        dry_run=dry_run,
                        applied_at=cancel_ts,
                    )
                    lease_closed = True
                cancel_entry = {
                    **job,
                    "applied_at": cancel_ts,
                    "path": "interrupted",
                    "status": "uncertain",
                    "uncertain": True,
                    "retry_count": prev_retry,
                    "error_message": cancel_msg,
                    "dry_run": dry_run,
                    "message": cancel_msg,
                }
                ledger = record_fn(jid, cancel_entry)
                raise
            except Exception as exc:
                if budget and lease_closed:
                    raise  # Never overwrite an already committed outcome on mirror failure.
                if budget:
                    # A browser failure can occur after the click but before a result arrives.
                    stamp = datetime.now().isoformat()
                    message = "Interrupted live attempt; verify before retrying."
                    if not complete_job_lease(uid, claim["queue_id"], worker_id, "uncertain",
                                              error_message=message, applied_at=stamp,
                                              dry_run=False, path="interrupted", attempt_state="unknown"):
                        raise LeaseLostError("Interrupted job no longer owned by this worker") from exc
                    outcome = {"status": "uncertain", "uncertain": True, "path": "interrupted",
                               "attempt_state": "unknown", "message": message}
                    ledger = record_fn(jid, {**job, **outcome, "applied_at": stamp, "dry_run": False,
                                             "error_message": message, "retry_count": prev_retry})
                    applied_results.append({"job": job, "result": outcome})
                    budget.finish(outcome, "uncertain")
                    budget.stop_reason = "interrupted"
                    break
                if (is_shutting_down() or "cannot schedule new futures after shutdown" in str(exc).lower()) and (not dry_run):
                    # If an unhandled exception happened during live shutdown, err on uncertain rather than requeuing blindly.
                    logger.warning(f"[{label} SHUTDOWN] Exception during live shutdown for {jid}: {exc}")
                    if not lease_closed:
                        complete_job_lease(
                            uid,
                            claim["queue_id"],
                            worker_id,
                            "uncertain",
                            error_message=f"Shutdown interruption: {exc}",
                            dry_run=dry_run,
                            applied_at=datetime.now().isoformat(),
                        )
                    break
                if is_shutting_down() or "cannot schedule new futures after shutdown" in str(exc).lower():
                    logger.warning(f"[{label} SHUTDOWN] Executor shut down during {jid}; preserving queue & history.")
                    if not lease_closed:
                        complete_job_lease(
                            uid,
                            claim["queue_id"],
                            worker_id,
                            "queued",
                            error_message="Deferred cleanly during server shutdown.",
                            requeue_on_shutdown=True,
                        )
                    break
                logger.error(f"[{label}] Error on {job.get('title')}: {exc}")
                err_entry = {
                    **job,
                    "applied_at": datetime.now().isoformat(),
                    "path": "error",
                    "status": "failed",
                    "retry_count": prev_retry + 1,
                    "error_message": str(exc),
                    "dry_run": dry_run,
                    "proof_screenshot": None,
                    "message": str(exc),
                }
                if not lease_closed:
                    complete_job_lease(uid, claim["queue_id"], worker_id, "failed", error_message=str(exc))
                ledger = record_fn(jid, err_entry)
                applied_results.append({"job": job, "result": {"status": "failed", "message": str(exc)}})
    finally:
        unregister_active_worker()

    return applied_results, ledger