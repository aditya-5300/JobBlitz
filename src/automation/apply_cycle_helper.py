"""Shared leased apply-cycle helpers for primary and secondary portal scrapers."""
import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid

from src.core.db.store import claim_specific_job, complete_job_lease, enqueue_job, renew_job_lease
from src.core.json_store import update_json_atomic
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

            if status in ("applied", "submitted"):
                # Live submissions always block; dry-run records only block another dry-run.
                if (not entry_dry) or dry_run:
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
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Enqueue, claim job-level leases, run apply_fn, and release leases safely."""
    uid = get_user_id()
    worker_id = f"{source_workflow}:{uuid.uuid4().hex[:8]}"
    label = portal_label or portal.capitalize()
    applied_results: List[Dict[str, Any]] = []
    seen_this_run: set[str] = set()

    for idx, job in enumerate(apply_queue):
        jid = job["job_id"]
        if excluded_companies and ProfileRepository.is_company_excluded(job.get("company", ""), excluded_companies):
            continue
        if jid in seen_this_run:
            continue
        seen_this_run.add(jid)

        enqueue_job(
            uid,
            jid,
            portal=portal,
            source_workflow=source_workflow,
            payload=job,
            priority=10 if source_workflow == "batch_apply" else 0,
            dry_run=dry_run,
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
        )
        if claim is None:
            logger.info(f"[{label} LEASE-SKIP] Job {jid} is currently leased or blocked.")
            continue

        prev_retry = int(ledger.get(jid, {}).get("retry_count", job.get("retry_count", 0)) or 0)
        logger.info(f"[{label} {idx + 1}/{len(apply_queue)}] Applying: {job.get('title')} @ {job.get('company')}")

        lease_closed = False
        try:
            res = await run_with_lease_heartbeat(
                uid=uid,
                queue_id=claim["queue_id"],
                worker_id=worker_id,
                coro=apply_fn(job),
                lease_seconds=300,
                heartbeat_interval=60.0,
            )
            res_status = res.get("status", "applied")
            if res_status == "expired":
                status = "expired"
                new_retry = prev_retry
                err_msg = res.get("message") or "Listing expired or unavailable"
            elif res_status == "skipped":
                status = "skipped"
                new_retry = prev_retry
                err_msg = res.get("message") or "Skipped"
            elif res_status in ("failed", "error"):
                status = "failed"
                new_retry = prev_retry + 1
                err_msg = res.get("message") or "Application failed"
            else:
                status = "applied"
                new_retry = prev_retry
                err_msg = None

            entry = {
                **job,
                "applied_at": datetime.now().isoformat(),
                "path": res.get("path", "path_3_external_ats"),
                "status": status,
                "retry_count": new_retry,
                "error_message": err_msg,
                "dry_run": dry_run,
                "proof_screenshot": res.get("proof_screenshot"),
                "message": res.get("message"),
            }
            if res.get("uncertain") or res_status == "uncertain":
                entry["status"] = "uncertain"
                entry["uncertain"] = True
                q_status = "uncertain"
            elif status == "expired":
                q_status = "expired"
            elif status == "skipped":
                q_status = "skipped"
            else:
                q_status = "completed" if status == "applied" else "failed"

            complete_job_lease(uid, claim["queue_id"], worker_id, q_status, error_message=err_msg)
            lease_closed = True
            ledger = record_fn(jid, entry)
            applied_results.append({"job": job, "result": res})

            if idx < len(apply_queue) - 1 and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
        except LeaseLostError as exc:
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
            ledger = record_fn(jid, lost_entry)
            applied_results.append({"job": job, "result": {"status": "uncertain", "uncertain": True, "message": str(exc)}})
        except asyncio.CancelledError:
            # Never auto-retry an interrupted submission; mark uncertain until reconciled.
            cancel_msg = "Task cancelled mid-application; status uncertain until reconciled."
            if not lease_closed:
                complete_job_lease(uid, claim["queue_id"], worker_id, "uncertain", error_message=cancel_msg)
                lease_closed = True
            cancel_entry = {
                **job,
                "applied_at": datetime.now().isoformat(),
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

    return applied_results, ledger