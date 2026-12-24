"""Transactional SQLite/SQLAlchemy store for applications, job queue leases, pending questions, and cron state."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
import shutil
import threading
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from src.core.db.engine import get_database_url, get_session
from src.core.db.models import (
    ApplicationRecord,
    CronStateRecord,
    JobQueueItem,
    PendingQuestionRecord,
    utc_now,
)
from src.core.json_store import read_json

_MIGRATION_LOCK = threading.Lock()
_MIGRATED_KEYS: set[Tuple[str, str]] = set()


def _user_data_dir(uid: str) -> Path:
    from src.core.user_context import STORAGE_ROOT
    import os
    root = Path(os.environ.get("JOB_HUNT_STORAGE_ROOT", str(STORAGE_ROOT))).resolve()
    return root / "users" / uid / "data"


def ensure_user_migrated(uid: str) -> None:
    """One-time, idempotent import of legacy per-user JSON files into SQLite."""
    db_url = get_database_url()
    cache_key = (db_url, uid)
    with _MIGRATION_LOCK:
        if cache_key in _MIGRATED_KEYS:
            return
        data_dir = _user_data_dir(uid)
        ledger_files = [
            ("naukri", data_dir / "applied_jobs.json"),
            ("indeed", data_dir / "indeed_applied_jobs.json"),
            ("cutshort", data_dir / "cutshort_applied_jobs.json"),
            ("wellfound", data_dir / "wellfound_applied_jobs.json"),
            ("hirist", data_dir / "hirist_applied_jobs.json"),
        ]
        pending_file = data_dir / "pending_questions.json"
        cron_file = data_dir / "cron_history.json"

        # Snapshot legacy JSON files once before transactional import for audit/rollback safety.
        source_files = [p for _, p in ledger_files if p.is_file()] + [
            p for p in (pending_file, cron_file) if p.is_file()
        ]
        if source_files:
            backup_dir = data_dir / "backups" / "pre_sqlite_migration"
            if not backup_dir.exists():
                backup_dir.mkdir(parents=True, exist_ok=True)
                for src_path in source_files:
                    shutil.copy2(src_path, backup_dir / src_path.name)

        with get_session(db_url, immediate=True) as s:
            for portal, path in ledger_files:
                if path.is_file():
                    raw = read_json(path, default={})
                    if isinstance(raw, dict):
                        for jid, entry in raw.items():
                            if not isinstance(entry, dict):
                                continue
                            exists = s.execute(
                                select(ApplicationRecord.id).where(
                                    ApplicationRecord.user_id == uid,
                                    ApplicationRecord.job_id == str(jid),
                                )
                            ).scalar_one_or_none()
                            if exists is None:
                                s.add(_build_app_record(uid, str(jid), entry, portal=entry.get("source") or portal))

            if pending_file.is_file():
                raw_pq = read_json(pending_file, default={})
                if isinstance(raw_pq, dict):
                    for jid, item in raw_pq.items():
                        if not isinstance(item, dict):
                            continue
                        exists = s.execute(
                            select(PendingQuestionRecord.id).where(
                                PendingQuestionRecord.user_id == uid,
                                PendingQuestionRecord.job_id == str(jid),
                            )
                        ).scalar_one_or_none()
                        if exists is None:
                            s.add(
                                PendingQuestionRecord(
                                    user_id=uid,
                                    job_id=str(jid),
                                    title=str(item.get("title", "")),
                                    company=str(item.get("company", "")),
                                    url=str(item.get("url", "")),
                                    location=str(item.get("location", "")),
                                    question=str(item.get("question", "")),
                                    choices_json=list(item.get("choices") or []),
                                    proof_screenshot=item.get("proof_screenshot"),
                                    status=str(item.get("status", "pending_candidate_answer")),
                                    detected_at=str(item.get("detected_at", "")),
                                )
                            )

            if cron_file.is_file():
                raw_cron = read_json(cron_file, default={})
                if isinstance(raw_cron, dict) and raw_cron:
                    existing_cron = s.get(CronStateRecord, uid)
                    if existing_cron is None:
                        s.add(
                            CronStateRecord(
                                user_id=uid,
                                is_running=bool(raw_cron.get("is_running", False)),
                                dry_run=bool(raw_cron.get("dry_run", True)),
                                active_portals_json=list(raw_cron.get("active_portals") or ["naukri"]),
                                last_run=raw_cron.get("last_run"),
                                next_run=raw_cron.get("next_run"),
                                total_cycles=int(raw_cron.get("total_cycles") or 0),
                                latest_summary_json=raw_cron.get("latest_summary"),
                            )
                        )
        _MIGRATED_KEYS.add(cache_key)


def _build_app_record(uid: str, job_id: str, entry: Dict[str, Any], portal: str = "naukri") -> ApplicationRecord:
    return ApplicationRecord(
        user_id=uid,
        job_id=job_id,
        portal=str(entry.get("source") or entry.get("portal") or portal),
        title=str(entry.get("title", ""))[:256],
        company=str(entry.get("company", ""))[:256],
        url=str(entry.get("url") or entry.get("job_url") or ""),
        location=str(entry.get("location", ""))[:256],
        age_days=int(entry.get("age_days") or 0),
        date_posted_str=str(entry.get("date_posted_str", ""))[:64],
        status=str(entry.get("status", "failed"))[:32],
        path=str(entry.get("path", "unknown"))[:64],
        retry_count=int(entry.get("retry_count") or 0),
        uncertain=bool(entry.get("uncertain", False)),
        dry_run=bool(entry.get("dry_run", True)),
        error_message=entry.get("error_message"),
        message=entry.get("message"),
        proof_screenshot=entry.get("proof_screenshot"),
        applied_at=str(entry.get("applied_at") or datetime.now().isoformat())[:64],
        extra_json=entry,
    )


def _app_record_to_dict(rec: ApplicationRecord) -> Dict[str, Any]:
    base = dict(rec.extra_json) if isinstance(rec.extra_json, dict) else {}
    base.update(
        {
            "job_id": rec.job_id,
            "source": rec.portal,
            "title": rec.title,
            "company": rec.company,
            "url": rec.url,
            "location": rec.location,
            "age_days": rec.age_days,
            "date_posted_str": rec.date_posted_str,
            "status": rec.status,
            "path": rec.path,
            "retry_count": rec.retry_count,
            "dry_run": rec.dry_run,
            "error_message": rec.error_message,
            "message": rec.message,
            "proof_screenshot": rec.proof_screenshot,
            "applied_at": rec.applied_at,
        }
    )
    if rec.uncertain:
        base["uncertain"] = True
    else:
        base.pop("uncertain", None)
    return base


# ---------------------------------------------------------------------------
# Applications Ledger
# ---------------------------------------------------------------------------
def load_applications(uid: str, portal: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    ensure_user_migrated(uid)
    with get_session() as s:
        stmt = select(ApplicationRecord).where(ApplicationRecord.user_id == uid)
        if portal:
            stmt = stmt.where(ApplicationRecord.portal == portal)
        rows = s.execute(stmt).scalars().all()
        return {r.job_id: _app_record_to_dict(r) for r in rows}


def _is_confirmed_live_record(rec: Optional[ApplicationRecord]) -> bool:
    """Return True if the record represents a confirmed non-dry-run submission."""
    if rec is None:
        return False
    return (not bool(rec.dry_run)) and (rec.status in ("applied", "submitted"))


def _is_blocking_app_record(rec: Optional[ApplicationRecord], dry_run: bool) -> bool:
    """Separate dry-run and live states: dry-run records never block live mode."""
    if rec is None:
        return False
    if rec.uncertain or rec.status == "uncertain":
        return True
    if rec.status in ("applied", "submitted"):
        if not rec.dry_run:
            return True
        return bool(dry_run)
    return False


def _delete_pending_question_in_session(s, uid: str, job_id: str) -> None:
    pq = s.execute(
        select(PendingQuestionRecord).where(
            PendingQuestionRecord.user_id == uid,
            PendingQuestionRecord.job_id == job_id,
        )
    ).scalar_one_or_none()
    if pq is not None:
        s.delete(pq)


def upsert_application(
    uid: str,
    job_id: str,
    entry: Dict[str, Any],
    portal: str = "naukri",
    require_existing: bool = False,
    *,
    session=None,
) -> bool:
    """Use the caller's lease transaction when provided, otherwise open a new one."""
    if session is None:
        ensure_user_migrated(uid)
    entry_dry = bool(entry.get("dry_run", True))
    entry_status = str(entry.get("status", "failed"))[:32]
    entry_uncertain = bool(entry.get("uncertain", False)) or entry_status == "uncertain"
    is_confirmed_live_write = (not entry_dry) and (entry_status in ("applied", "submitted")) and (not entry_uncertain)

    with (nullcontext(session) if session is not None else get_session(immediate=True)) as s:
        rec = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if rec is None:
            if require_existing:
                return False
            s.add(_build_app_record(uid, job_id, entry, portal=portal))
            if is_confirmed_live_write:
                _delete_pending_question_in_session(s, uid, job_id)
            return True

        # Never overwrite an uncertain record automatically without explicit reconciliation.
        if rec.uncertain or rec.status == "uncertain":
            return False

        # Never overwrite a confirmed live submission with dry-run or non-applied results.
        if _is_confirmed_live_record(rec):
            if entry_dry or entry_status not in ("applied", "submitted"):
                return False
        elif rec.status in ("applied", "submitted", "dry_run_verified") and rec.dry_run:
            # A prior dry-run success must not block/hide subsequent Live Mode outcomes (including failures),
            # while a dry-run 'failed' write still cannot downgrade a prior dry-run success record.
            if entry_dry and entry_status not in ("applied", "submitted", "dry_run_verified"):
                return False

        rec.portal = str(entry.get("source") or entry.get("portal") or rec.portal or portal)
        rec.title = str(entry.get("title", rec.title))[:256]
        rec.company = str(entry.get("company", rec.company))[:256]
        rec.url = str(entry.get("url") or entry.get("job_url") or rec.url)
        rec.location = str(entry.get("location", rec.location))[:256]
        rec.age_days = int(entry.get("age_days", rec.age_days) or 0)
        rec.date_posted_str = str(entry.get("date_posted_str", rec.date_posted_str))[:64]
        rec.status = str(entry.get("status", rec.status))[:32]
        rec.path = str(entry.get("path", rec.path))[:64]
        rec.retry_count = int(entry.get("retry_count", rec.retry_count) or 0)
        rec.uncertain = bool(entry.get("uncertain", False))
        rec.dry_run = bool(entry.get("dry_run", rec.dry_run))
        rec.error_message = entry.get("error_message")
        rec.message = entry.get("message")
        rec.proof_screenshot = entry.get("proof_screenshot") or rec.proof_screenshot
        rec.applied_at = str(entry.get("applied_at") or datetime.now().isoformat())[:64]
        rec.extra_json = entry
        if is_confirmed_live_write:
            _delete_pending_question_in_session(s, uid, job_id)
        return True


def delete_applications_guarded(uid: str, job_ids: Iterable[str]) -> Dict[str, Any]:
    """Delete only non-protected applications, preserving confirmed-live, already-applied, uncertain, and leased records."""
    ensure_user_migrated(uid)
    targets = [str(j) for j in job_ids if j]
    if not targets:
        return {"deleted_ids": [], "protected": {}}
    removed: List[str] = []
    protected: Dict[str, str] = {}
    with get_session(immediate=True) as s:
        leased_ids = set(
            s.execute(
                select(JobQueueItem.job_id).where(
                    JobQueueItem.user_id == uid,
                    JobQueueItem.job_id.in_(targets),
                    JobQueueItem.status == "leased",
                )
            ).scalars().all()
        )
        rows = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id.in_(targets),
            )
        ).scalars().all()
        for r in rows:
            st = (r.status or "").strip().lower()
            pth = (r.path or "").strip().lower()
            if r.job_id in leased_ids:
                protected[r.job_id] = "active_lease"
                continue
            if bool(r.uncertain) or st == "uncertain":
                protected[r.job_id] = "uncertain"
                continue
            if pth == "already_applied" or st == "skipped":
                protected[r.job_id] = "already_applied"
                continue
            if (not bool(r.dry_run)) and st in ("applied", "submitted"):
                protected[r.job_id] = "confirmed_live"
                continue
            removed.append(r.job_id)
            s.delete(r)

        if removed:
            q_rows = s.execute(
                select(JobQueueItem).where(
                    JobQueueItem.user_id == uid,
                    JobQueueItem.job_id.in_(removed),
                    JobQueueItem.status.in_(("queued",)),
                )
            ).scalars().all()
            for q in q_rows:
                s.delete(q)
    return {"deleted_ids": removed, "protected": protected}


def delete_applications(uid: str, job_ids: Iterable[str]) -> List[str]:
    """Delete only non-protected applications and queued items for those job_ids."""
    return list(delete_applications_guarded(uid, job_ids).get("deleted_ids") or [])


# ---------------------------------------------------------------------------
# Persistent Job Queue & Job-Level Leases
# ---------------------------------------------------------------------------
def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _mark_application_uncertain_in_session(
    s,
    uid: str,
    job_id: str,
    portal: str,
    reason: str,
    payload: Optional[Dict[str, Any]] = None,
    dry_run: Optional[bool] = None,
    applied_at: Optional[str] = None,
    proof_screenshot: Optional[str] = None,
    source_workflow: Optional[str] = None,
    path: Optional[str] = None,
    attempt_state: Optional[str] = None,
) -> None:
    """Flag ambiguous/interrupted submissions uncertain while preserving prior history metadata."""
    rec = s.execute(
        select(ApplicationRecord).where(
            ApplicationRecord.user_id == uid,
            ApplicationRecord.job_id == job_id,
        )
    ).scalar_one_or_none()
    if rec is None:
        job_data = dict(payload or {})
        effective_dry = bool(job_data.get("dry_run", False)) if dry_run is None else bool(dry_run)
        job_data.update(
            {
                "job_id": job_id,
                "source": portal,
                "status": "uncertain",
                "uncertain": True,
                "dry_run": effective_dry,
                "error_message": reason,
                "message": reason,
            }
        )
        if applied_at:
            job_data["applied_at"] = applied_at
        if proof_screenshot:
            job_data["proof_screenshot"] = proof_screenshot
        if source_workflow:
            job_data["source_workflow"] = source_workflow
        if path:
            job_data["path"] = path
        if attempt_state:
            job_data["attempt_state"] = attempt_state
        s.add(_build_app_record(uid, job_id, job_data, portal=portal))
        return

    if _is_confirmed_live_record(rec):
        return
    # Preserve prior Dry-Run or earlier attempt snapshot inside extra_json before transitioning to uncertain.
    raw = dict(rec.extra_json or {})
    history = list(raw.get("previous_history") or [])
    history.append(
        {
            "status": rec.status,
            "dry_run": bool(rec.dry_run),
            "applied_at": rec.applied_at,
            "path": rec.path,
            "uncertain": bool(rec.uncertain),
        }
    )
    raw["previous_history"] = history[-5:]
    if dry_run is not None:
        rec.dry_run = bool(dry_run)
        raw["dry_run"] = bool(dry_run)
    if applied_at:
        rec.applied_at = applied_at
        raw["applied_at"] = applied_at
    if proof_screenshot:
        rec.proof_screenshot = proof_screenshot
        raw["proof_screenshot"] = proof_screenshot
    if source_workflow:
        raw["source_workflow"] = source_workflow
    if path and (not rec.path or rec.path == "unknown"):
        rec.path = str(path)[:64]
        raw["path"] = path
    if attempt_state:
        raw["attempt_state"] = attempt_state
    rec.status = "uncertain"
    rec.uncertain = True
    rec.error_message = reason
    rec.message = reason
    raw["status"] = "uncertain"
    raw["uncertain"] = True
    raw["error_message"] = reason
    raw["message"] = reason
    rec.extra_json = raw


def _reclaim_expired_in_session(s, uid: Optional[str] = None) -> int:
    """Mark expired leased items as uncertain instead of auto-retrying interrupted submissions."""
    now = utc_now()
    stmt = select(JobQueueItem).where(
        JobQueueItem.status == "leased",
        JobQueueItem.lease_expires_at.is_not(None),
        JobQueueItem.lease_expires_at <= now,
    )
    if uid is not None:
        stmt = stmt.where(JobQueueItem.user_id == uid)
    expired = s.execute(stmt).scalars().all()
    count = 0
    reason = "Lease expired before completion (interrupted submission); manual reconciliation required."
    for item in expired:
        item.status = "uncertain"
        item.last_error = reason
        item.lease_owner = None
        item.lease_expires_at = None
        _mark_application_uncertain_in_session(
            s,
            item.user_id,
            item.job_id,
            item.portal,
            reason,
            payload=item.payload_json,
        )
        count += 1
    return count


def recover_expired_leases(uid: Optional[str] = None) -> int:
    """Mark expired job leases as uncertain so interrupted submissions are never auto-retried."""
    with get_session(immediate=True) as s:
        return _reclaim_expired_in_session(s, uid=uid)


def compute_discovery_priority(age_days: Optional[int], date_unknown: bool = False) -> int:
    """Map posting age into freshness priority buckets (newest first, date_unknown lowest)."""
    if date_unknown or age_days is None:
        return 10
    if age_days <= 0:
        return 100
    if age_days <= 3:
        return 80
    if age_days <= 7:
        return 60
    if age_days <= 14:
        return 40
    return 20


def _effective_queue_priority(item: JobQueueItem, now: datetime) -> Tuple[int, float, int]:
    """Compute effective queue priority with anti-starvation aging (+5 every 6h, capped at +80)."""
    created = _ensure_utc(item.created_at) or now
    waited_hours = max(0.0, (now - created).total_seconds() / 3600.0)
    aging_bonus = min(80, int(waited_hours // 6) * 5)
    # Sort key: higher effective priority first, then older created_at, then lower id.
    return (int(item.priority or 0) + aging_bonus, -created.timestamp(), -int(item.id or 0))


def _previous_live_failure(session, uid, job_id, app):
    """Supervised validation must not replay a failed attempt, even from a stale snapshot."""
    if app is not None:
        if not app.dry_run and app.status in ("failed", "error"):
            return True
        for prior in (app.extra_json or {}).get("previous_history", []):
            if prior.get("status") in ("failed", "error") and not prior.get("dry_run"):
                return True
    failures = session.scalars(select(JobQueueItem.payload_json).where(
        JobQueueItem.user_id == uid, JobQueueItem.job_id == job_id,
        JobQueueItem.status.in_(("failed", "error")),
    ))
    return any(not (payload or {}).get("dry_run") for payload in failures)


def supervised_failure_ids(uid):
    """Read historical failures without mutating their queue or ledger status."""
    with get_session() as s:
        ids = {row.job_id for row in s.scalars(select(ApplicationRecord).where(
            ApplicationRecord.user_id == uid
        )) if (not row.dry_run and row.status in ("failed", "error")) or any(
            h.get("status") in ("failed", "error") and not h.get("dry_run")
            for h in (row.extra_json or {}).get("previous_history", [])
        )}
        ids.update(jid for jid, payload in s.execute(select(JobQueueItem.job_id, JobQueueItem.payload_json).where(
            JobQueueItem.user_id == uid, JobQueueItem.status.in_(("failed", "error")),
        )) if not (payload or {}).get("dry_run"))
        return ids


def _protected_live_candidate(s, uid, job_id, app):
    """Recheck live exclusions under the same write lock as enqueue or claim."""
    if app is not None and not app.dry_run:
        if app.status not in ("failed", "error") or app.retry_count >= 3:
            return True
        if (app.extra_json or {}).get("attempt_state") in ("submission_attempted", "submitted_unverified", "unknown"):
            return True
    if s.scalar(select(PendingQuestionRecord.id).where(
        PendingQuestionRecord.user_id == uid, PendingQuestionRecord.job_id == job_id
    ).limit(1)) is not None:
        return True
    return s.scalar(select(JobQueueItem.id).where(
        JobQueueItem.user_id == uid, JobQueueItem.job_id == job_id,
        JobQueueItem.status == "uncertain",
    ).limit(1)) is not None


def _enqueue_one_in_session(
    s,
    uid: str,
    job_id: str,
    portal: str,
    source_workflow: str,
    payload: Optional[Dict[str, Any]],
    priority: int,
    dry_run: Optional[bool],
    backlog_cap: int,
    allow_live_promotion: bool = False,
    protect_live: bool = False,
) -> Dict[str, Any]:
    """Transactionally enqueue one job with mode separation, COUNT/LIMIT capacity control, and deferred preservation."""
    job_payload = dict(payload or {})
    effective_dry = bool(job_payload.get("dry_run", True)) if dry_run is None else bool(dry_run)
    job_payload["dry_run"] = effective_dry

    app_row = s.execute(
        select(ApplicationRecord).where(
            ApplicationRecord.user_id == uid,
            ApplicationRecord.job_id == job_id,
        )
    ).scalar_one_or_none()
    if _is_blocking_app_record(app_row, dry_run=effective_dry):
        return {"enqueued": False, "reason": "already_applied_or_uncertain"}

    if protect_live and _protected_live_candidate(s, uid, job_id, app_row):
        return {"enqueued": False, "reason": "protected_live_record"}

    # Partial unique index uq_job_queue_active_user_job backs active queued/leased claims.
    active_q = s.execute(
        select(JobQueueItem).where(
            JobQueueItem.user_id == uid,
            JobQueueItem.job_id == job_id,
            JobQueueItem.status.in_(("queued", "leased")),
        )
    ).scalar_one_or_none()
    if active_q is not None:
        if active_q.status == "leased":
            return {"enqueued": False, "reason": "already_queued_or_leased", "queue_id": active_q.id}
        active_dry = bool((active_q.payload_json or {}).get("dry_run", True))
        if active_dry != effective_dry:
            # Never consume or overwrite a queued live job during a dry-run scan.
            if effective_dry and not active_dry:
                return {"enqueued": False, "reason": "live_queued_preserved", "queue_id": active_q.id}
            # Never silently promote dry-run queued work to live without explicit authorization.
            if (not effective_dry) and active_dry:
                if not allow_live_promotion:
                    return {"enqueued": False, "reason": "dry_run_queued_not_promoted", "queue_id": active_q.id}
                updated_payload = dict(active_q.payload_json or {})
                updated_payload["dry_run"] = False
                active_q.payload_json = updated_payload
        if priority > active_q.priority:
            active_q.priority = priority
        return {"enqueued": False, "reason": "already_queued_or_leased", "queue_id": active_q.id}

    # Check if an earlier deferred entry exists for this job so we promote it rather than duplicating.
    deferred_q = s.execute(
        select(JobQueueItem).where(
            JobQueueItem.user_id == uid,
            JobQueueItem.job_id == job_id,
            JobQueueItem.status == "deferred",
        )
    ).scalar_one_or_none()

    queued_count = int(
        s.execute(
            select(func.count(JobQueueItem.id)).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.status == "queued",
            )
        ).scalar_one()
        or 0
    )

    displaced_job_id = None
    target_status = "queued"
    if queued_count >= backlog_cap:
        lowest = s.execute(
            select(JobQueueItem)
            .where(JobQueueItem.user_id == uid, JobQueueItem.status == "queued")
            .order_by(JobQueueItem.priority.asc(), JobQueueItem.created_at.asc(), JobQueueItem.id.asc())
            .limit(1)
        ).scalar_one_or_none()
        if lowest is not None and int(priority) > int(lowest.priority or 0):
            # Move displaced lower-priority opportunity to 'deferred' (never 'expired') so it stays recoverable.
            lowest.status = "deferred"
            lowest.last_error = f"Deferred by higher-priority job {job_id} at backlog limit ({backlog_cap})."
            displaced_job_id = lowest.job_id
        else:
            # Store overflow opportunity as 'deferred' rather than silently dropping it.
            target_status = "deferred"

    if deferred_q is not None:
        deferred_q.status = target_status
        deferred_q.priority = max(int(deferred_q.priority or 0), int(priority))
        deferred_q.payload_json = job_payload
        deferred_q.source_workflow = source_workflow
        deferred_q.last_error = (
            f"Queue backlog saturated ({backlog_cap}); deferred for reconsideration."
            if target_status == "deferred"
            else None
        )
        s.flush()
        if target_status == "deferred":
            return {
                "enqueued": False,
                "deferred": True,
                "reason": "queue_backlog_saturated",
                "queued_count": queued_count,
                "max_queue_backlog": backlog_cap,
                "queue_id": deferred_q.id,
            }
        res = {"enqueued": True, "queue_id": deferred_q.id}
        if displaced_job_id:
            res["displaced_job_id"] = displaced_job_id
        return res

    item = JobQueueItem(
        user_id=uid,
        job_id=job_id,
        portal=portal,
        source_workflow=source_workflow,
        title=str(job_payload.get("title", ""))[:256],
        company=str(job_payload.get("company", ""))[:256],
        url=str(job_payload.get("url") or job_payload.get("job_url") or ""),
        location=str(job_payload.get("location", ""))[:256],
        payload_json=job_payload,
        status=target_status,
        priority=priority,
        attempts=0,
        max_attempts=3,
        last_error=(
            f"Queue backlog saturated ({backlog_cap}); deferred for reconsideration."
            if target_status == "deferred"
            else None
        ),
    )
    s.add(item)
    try:
        s.flush()
    except IntegrityError:
        s.rollback()
        return {"enqueued": False, "reason": "already_queued_or_leased"}

    if target_status == "deferred":
        return {
            "enqueued": False,
            "deferred": True,
            "reason": "queue_backlog_saturated",
            "queued_count": queued_count,
            "max_queue_backlog": backlog_cap,
            "queue_id": item.id,
        }
    res = {"enqueued": True, "queue_id": item.id}
    if displaced_job_id:
        res["displaced_job_id"] = displaced_job_id
    return res


def enqueue_job(
    uid: str,
    job_id: str,
    portal: str = "naukri",
    source_workflow: str = "batch_apply",
    payload: Optional[Dict[str, Any]] = None,
    priority: int = 0,
    dry_run: Optional[bool] = None,
    max_queue_backlog: int = 1000,
    allow_live_promotion: bool = False,
) -> Dict[str, Any]:
    """Deduplicated enqueue into SQLite job_queue, respecting dry-run vs live separation and backlog limits."""
    ensure_user_migrated(uid)
    backlog_cap = max(1, int(max_queue_backlog or 1000))
    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)
        return _enqueue_one_in_session(
            s,
            uid=uid,
            job_id=job_id,
            portal=portal,
            source_workflow=source_workflow,
            payload=payload,
            priority=priority,
            dry_run=dry_run,
            backlog_cap=backlog_cap,
            allow_live_promotion=allow_live_promotion,
        )


def enqueue_jobs_bulk(
    uid: str,
    jobs: List[Dict[str, Any]],
    portal: str = "naukri",
    source_workflow: str = "batch_apply",
    dry_run: Optional[bool] = None,
    max_queue_backlog: int = 1000,
    allow_live_promotion: bool = False,
    supervised: bool = False,
) -> Dict[str, Any]:
    """Enqueue multiple discovered jobs in a single immediate SQLite transaction for high throughput."""
    ensure_user_migrated(uid)
    backlog_cap = max(1, int(max_queue_backlog or 1000))
    enqueued_count = 0
    deferred_count = 0
    displaced_count = 0
    backlog_saturated = False

    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)
        for job in jobs:
            jid = job.get("job_id")
            if not jid:
                continue
            if supervised:
                app = s.scalar(select(ApplicationRecord).where(
                    ApplicationRecord.user_id == uid, ApplicationRecord.job_id == jid))
                if _previous_live_failure(s, uid, jid, app):
                    continue
            age_days = job.get("age_days", 0)
            date_unknown = bool(job.get("date_unknown", False))
            priority = int(job.get("priority") or compute_discovery_priority(age_days, date_unknown=date_unknown))
            res = _enqueue_one_in_session(
                s,
                uid=uid,
                job_id=jid,
                portal=portal,
                source_workflow=source_workflow,
                payload=job,
                priority=priority,
                dry_run=dry_run,
                backlog_cap=backlog_cap,
                allow_live_promotion=allow_live_promotion,
                protect_live=portal == "naukri" and not dry_run,
            )
            if res.get("enqueued"):
                enqueued_count += 1
                if res.get("displaced_job_id"):
                    displaced_count += 1
            elif res.get("deferred") or res.get("reason") == "queue_backlog_saturated":
                deferred_count += 1
                backlog_saturated = True
    return {
        "enqueued": enqueued_count,
        "deferred": deferred_count,
        "displaced": displaced_count,
        "backlog_saturated": backlog_saturated,
    }


def mark_queue_items_status(uid: str, updates: Dict[str, Tuple[str, Optional[str]]]) -> int:
    """Update status/last_error on queued items (e.g. skipped/expired during pre-apply revalidation)."""
    if not updates:
        return 0
    ensure_user_migrated(uid)
    changed = 0
    with get_session(immediate=True) as s:
        rows = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.job_id.in_(list(updates.keys())),
                JobQueueItem.status.in_(("queued", "deferred")),
            )
        ).scalars().all()
        for row in rows:
            new_status, err_msg = updates[row.job_id]
            row.status = new_status
            if err_msg is not None:
                row.last_error = err_msg
            changed += 1
    return changed


def _deferred_block_reason(
    row: JobQueueItem,
    *,
    row_dry: bool,
    pending_jids: set[str],
    protected_queue_jids: set[str],
    app_rec: Optional[ApplicationRecord],
) -> Optional[str]:
    """Return an explicit block reason if a deferred queue item must not be reactivated."""
    if row.job_id in pending_jids:
        return "pending_question"
    if row.job_id in protected_queue_jids:
        return "queue_uncertain"
    if app_rec is None:
        return None
    if _is_blocking_app_record(app_rec, dry_run=row_dry):
        if app_rec.uncertain or app_rec.status == "uncertain":
            return "application_uncertain"
        if not app_rec.dry_run:
            return "confirmed_live_application"
        return "dry_run_completed"
    app_status = str(app_rec.status or "").strip().lower()
    if app_status in ("needs_user_answer", "needs_review", "in_progress"):
        return f"application_{app_status}"
    if app_status == "failed":
        extra = app_rec.extra_json if isinstance(app_rec.extra_json, dict) else {}
        attempt_state = str(extra.get("attempt_state") or "").strip().lower()
        if attempt_state in ("submission_attempted", "submitted_unverified"):
            return f"protected_{attempt_state}"
        max_attempts = max(1, int(row.max_attempts or 3))
        if int(app_rec.retry_count or 0) >= max_attempts:
            return "retry_limit_reached"
    return None


def requeue_deferred_jobs(
    uid: str,
    max_queue_backlog: int = 1000,
    dry_run: Optional[bool] = None,
    portal: Optional[str] = None,
    supervised: bool = False,
) -> int:
    """Atomically and idempotently promote eligible capacity-deferred jobs back into queued status."""
    ensure_user_migrated(uid)
    backlog_cap = max(1, int(max_queue_backlog or 1000))
    portal_filter = str(portal or "").strip().lower() or None
    promoted = 0
    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)
        queued_count = int(
            s.execute(
                select(func.count(JobQueueItem.id)).where(
                    JobQueueItem.user_id == uid,
                    JobQueueItem.status == "queued",
                )
            ).scalar_one()
            or 0
        )
        available_slots = max(0, backlog_cap - queued_count)
        if available_slots <= 0:
            return 0
        deferred_rows = s.execute(
            select(JobQueueItem)
            .where(JobQueueItem.user_id == uid, JobQueueItem.status == "deferred")
            .order_by(JobQueueItem.priority.desc(), JobQueueItem.created_at.asc(), JobQueueItem.id.asc())
        ).scalars().all()
        if not deferred_rows:
            return 0

        active_queue_jids = {
            jid
            for jid in s.execute(
                select(JobQueueItem.job_id).where(
                    JobQueueItem.user_id == uid,
                    JobQueueItem.status.in_(("queued", "leased")),
                )
            ).scalars().all()
        }
        protected_queue_jids = {
            jid
            for jid in s.execute(
                select(JobQueueItem.job_id).where(
                    JobQueueItem.user_id == uid,
                    JobQueueItem.status == "uncertain",
                )
            ).scalars().all()
        }
        pending_jids = {
            jid
            for jid in s.execute(
                select(PendingQuestionRecord.job_id).where(PendingQuestionRecord.user_id == uid)
            ).scalars().all()
        }
        app_by_jid = {
            rec.job_id: rec
            for rec in s.execute(
                select(ApplicationRecord).where(ApplicationRecord.user_id == uid)
            ).scalars().all()
        }

        promoted_jids: set[str] = set()
        for row in deferred_rows:
            if portal_filter and str(row.portal or "").strip().lower() != portal_filter:
                continue
            row_dry = bool((row.payload_json or {}).get("dry_run", True))
            if supervised and _previous_live_failure(s, uid, row.job_id, app_by_jid.get(row.job_id)):
                continue
            block_reason = _deferred_block_reason(
                row,
                row_dry=row_dry,
                pending_jids=pending_jids,
                protected_queue_jids=protected_queue_jids,
                app_rec=app_by_jid.get(row.job_id),
            )
            if block_reason in ("pending_question", "application_needs_user_answer"):
                # Preserve deferred status while awaiting user answer so Action Center resolution can reclaim it.
                continue
            if block_reason is not None:
                row.status = "skipped"
                row.last_error = f"Superseded before requeue ({block_reason}); historical evidence preserved."
                continue
            if row.job_id in active_queue_jids or row.job_id in promoted_jids:
                row.status = "skipped"
                row.last_error = "Superseded duplicate deferred entry; active or higher-priority queue item retained."
                continue
            if dry_run is not None and row_dry != bool(dry_run):
                continue
            if promoted >= available_slots:
                continue
            row.status = "queued"
            row.last_error = None
            promoted_jids.add(row.job_id)
            active_queue_jids.add(row.job_id)
            promoted += 1
    return promoted


def _queue_item_to_dict(item: JobQueueItem) -> Dict[str, Any]:
    return {
        "queue_id": item.id,
        "user_id": item.user_id,
        "job_id": item.job_id,
        "portal": item.portal,
        "source_workflow": item.source_workflow,
        "title": item.title,
        "company": item.company,
        "url": item.url,
        "location": item.location,
        "payload": dict(item.payload_json or {}),
        "status": item.status,
        "priority": item.priority,
        "attempts": item.attempts,
        "lease_owner": item.lease_owner,
        "lease_expires_at": item.lease_expires_at.isoformat() if item.lease_expires_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


def claim_next_job(
    uid: str,
    worker_id: str,
    lease_seconds: int = 300,
    source_workflow: Optional[str] = None,
    portal: Optional[str] = None,
    dry_run: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically claim the next queued job for uid using freshness priority + anti-starvation aging."""
    ensure_user_migrated(uid)
    now = utc_now()
    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)
        stmt = select(JobQueueItem).where(
            JobQueueItem.user_id == uid,
            JobQueueItem.status == "queued",
        )
        if source_workflow:
            stmt = stmt.where(JobQueueItem.source_workflow == source_workflow)
        if portal:
            stmt = stmt.where(JobQueueItem.portal == portal)
        candidates = s.execute(stmt).scalars().all()
        if dry_run is not None:
            candidates = [
                c for c in candidates
                if bool((c.payload_json or {}).get("dry_run", True)) == bool(dry_run)
            ]
        if not candidates:
            return None
        item = max(candidates, key=lambda c: _effective_queue_priority(c, now))
        item.status = "leased"
        item.lease_owner = worker_id
        item.claimed_at = now
        item.lease_expires_at = now + timedelta(seconds=lease_seconds)
        item.attempts += 1
        s.flush()
        return _queue_item_to_dict(item)


def expire_stale_queued_jobs(uid: str, max_age_days: int = 30) -> int:
    """Expire queued backlog items whose estimated age exceeds max_age_days."""
    ensure_user_migrated(uid)
    now = utc_now()
    limit_days = max(0, int(max_age_days or 30))
    expired_count = 0
    with get_session(immediate=True) as s:
        queued = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.status == "queued",
            )
        ).scalars().all()
        for item in queued:
            payload = dict(item.payload_json or {})
            base_age = payload.get("age_days")
            date_unknown = bool(payload.get("date_unknown"))
            created = _ensure_utc(item.created_at) or now
            elapsed_days = max(0.0, (now - created).total_seconds() / 86400.0)
            if base_age is not None and not date_unknown:
                est_age = float(base_age) + elapsed_days
            else:
                est_age = elapsed_days
            if est_age > float(limit_days):
                item.status = "expired"
                item.last_error = f"Listing expired in backlog (estimated age {est_age:.1f}d > {limit_days}d limit)."
                expired_count += 1
    return expired_count


def claim_specific_job(
    uid: str,
    job_id: str,
    worker_id: str,
    lease_seconds: int = 300,
    portal: str = "naukri",
    source_workflow: str = "resolve_question",
    payload: Optional[Dict[str, Any]] = None,
    dry_run: Optional[bool] = None,
    allow_live_promotion: bool = False,
    require_queued: bool = False,
    supervised: bool = False,
) -> Optional[Dict[str, Any]]:
    """Atomically claim a specific job_id without blocking other jobs, enforcing mode separation."""
    ensure_user_migrated(uid)
    now = utc_now()
    job_payload = dict(payload or {})
    effective_dry = bool(job_payload.get("dry_run", False)) if dry_run is None else bool(dry_run)
    job_payload["dry_run"] = effective_dry

    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)

        app_row = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if _is_blocking_app_record(app_row, dry_run=effective_dry):
            return None

        active = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.job_id == job_id,
                JobQueueItem.status.in_(("queued", "leased")),
            )
        ).scalar_one_or_none()
        if supervised and _previous_live_failure(s, uid, job_id, app_row):
            return None
        if require_queued or supervised:
            # A concurrent cycle can finish or defer work after discovery. Never
            # create a replacement lease from that stale candidate snapshot.
            if active is None or active.status != "queued" or active.portal != portal:
                return None
            if _protected_live_candidate(s, uid, job_id, app_row):
                return None
        if active is not None:
            if active.status == "leased" and active.lease_owner != worker_id:
                return None
            if active.status == "queued":
                active_dry = bool((active.payload_json or {}).get("dry_run", True))
                if effective_dry and not active_dry:
                    # Never let dry-run claim/consume a live queued job.
                    return None
                if (not effective_dry) and active_dry:
                    if not allow_live_promotion:
                        return None
                    updated_payload = dict(active.payload_json or {})
                    updated_payload["dry_run"] = False
                    active.payload_json = updated_payload
            item = active
        else:
            item = JobQueueItem(
                user_id=uid,
                job_id=job_id,
                portal=portal,
                source_workflow=source_workflow,
                title=str(job_payload.get("title", ""))[:256],
                company=str(job_payload.get("company", ""))[:256],
                url=str(job_payload.get("url") or job_payload.get("job_url") or ""),
                location=str(job_payload.get("location", ""))[:256],
                payload_json=job_payload,
                status="queued",
                priority=100,
                attempts=0,
                max_attempts=3,
            )
            s.add(item)
            try:
                s.flush()
            except IntegrityError:
                s.rollback()
                return None

        item.status = "leased"
        item.lease_owner = worker_id
        item.claimed_at = now
        item.lease_expires_at = now + timedelta(seconds=lease_seconds)
        item.attempts += 1
        s.flush()
        return _queue_item_to_dict(item)


def resolve_canonical_job_id(
    uid: str,
    url: str = "",
    portal: str = "",
    explicit_job_id: str = "",
) -> str:
    """Resolve canonical job_id and safely reconcile any legacy direct_/auto_ alias with the same URL."""
    from src.core.job_identity import canonicalize_job_id, normalize_job_url

    canon_id = canonicalize_job_id(url=url, portal=portal, explicit_job_id=explicit_job_id)
    norm_url = normalize_job_url(url)
    if not norm_url:
        return canon_id

    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        existing_canon = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id == canon_id,
            )
        ).scalar_one_or_none()
        if existing_canon is not None:
            return canon_id

        # Check for legacy alias rows (direct_<md5> / auto_<md5>) matching this normalized URL
        alias_rows = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id.like("direct_%") | ApplicationRecord.job_id.like("auto_%"),
            )
        ).scalars().all()
        for row in alias_rows:
            if normalize_job_url(row.url) == norm_url:
                old_id = row.job_id
                row.job_id = canon_id
                for q in s.execute(
                    select(JobQueueItem).where(
                        JobQueueItem.user_id == uid,
                        JobQueueItem.job_id == old_id,
                    )
                ).scalars().all():
                    q.job_id = canon_id
                for pq in s.execute(
                    select(PendingQuestionRecord).where(
                        PendingQuestionRecord.user_id == uid,
                        PendingQuestionRecord.job_id == old_id,
                    )
                ).scalars().all():
                    pq.job_id = canon_id
                break
    return canon_id


def classify_job_block_status(
    uid: str,
    job_id: str,
    dry_run: bool = False,
) -> Tuple[str, str]:
    """Return (status_code, user_message) explaining truthfully why a job cannot be claimed right now."""
    from src.core.locks import is_shutting_down
    if is_shutting_down():
        return (
            "shutdown",
            "Server is shutting down. Please try again after restart.",
        )
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)
        active = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.job_id == job_id,
                JobQueueItem.status == "leased",
            )
        ).scalar_one_or_none()
        if active is not None:
            return (
                "busy_job",
                "Another workflow is currently applying to this job. Please try again later.",
            )

        app_row = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if app_row is not None:
            if app_row.uncertain or app_row.status == "uncertain":
                return (
                    "uncertain",
                    "The previous application attempt could not be verified. Please review the application status before retrying.",
                )
            if app_row.status in ("applied", "submitted", "dry_run_verified") and ((not app_row.dry_run) or dry_run):
                if (not app_row.dry_run) and app_row.status in ("applied", "submitted"):
                    return (
                        "already_applied",
                        "This job application has already been successfully submitted and verified. No further action is required.",
                    )
                if dry_run:
                    return (
                        "already_applied",
                        "This job was already verified in dry-run mode.",
                    )
            app_status = str(app_row.status or "").strip().lower()
            if app_status == "needs_user_answer":
                has_pq = (
                    s.execute(
                        select(PendingQuestionRecord.job_id).where(
                            PendingQuestionRecord.user_id == uid,
                            PendingQuestionRecord.job_id == job_id,
                        )
                    ).scalar_one_or_none()
                    is not None
                )
                if has_pq:
                    return (
                        "needs_user_answer",
                        "This job is paused awaiting your screening answer in Action Center.",
                    )
                return (
                    "needs_user_answer",
                    "This job previously paused for a screening question and was dismissed from Action Center.",
                )
            if app_status in ("failed", "error") and int(app_row.retry_count or 0) >= 3:
                return (
                    "retry_limit_reached",
                    "Maximum retry attempts reached for this job.",
                )
            if app_status == "skipped":
                return (
                    "skipped",
                    "This job was previously skipped and is not eligible for automatic retry.",
                )

    return (
        "blocked",
        "This job is not currently eligible for application.",
    )


def renew_job_lease(
    uid: str,
    queue_id: int,
    worker_id: str,
    lease_seconds: int = 300,
) -> bool:
    """Extend an active lease only when owned by worker_id and not yet expired."""
    now = utc_now()
    with get_session(immediate=True) as s:
        item = s.get(JobQueueItem, queue_id)
        if item is None or item.user_id != uid:
            return False
        if item.status != "leased" or item.lease_owner != worker_id:
            return False
        exp = _ensure_utc(item.lease_expires_at)
        if exp is not None and exp <= now:
            _reclaim_expired_in_session(s, uid=uid)
            return False
        item.lease_expires_at = now + timedelta(seconds=lease_seconds)
        return True


def complete_job_lease(
    uid: str,
    queue_id: int,
    worker_id: str,
    final_status: str,
    error_message: Optional[str] = None,
    dry_run: Optional[bool] = None,
    applied_at: Optional[str] = None,
    proof_screenshot: Optional[str] = None,
    requeue_on_shutdown: bool = False,
    path: Optional[str] = None,
    attempt_state: Optional[str] = None,
    application_entry: Optional[Dict[str, Any]] = None,
) -> bool:
    """Release a job-level lease after verifying active ownership (rejects stale workers)."""
    now = utc_now()
    with get_session(immediate=True) as s:
        item = s.get(JobQueueItem, queue_id)
        if item is None or item.user_id != uid:
            return False
        if item.status != "leased" or item.lease_owner != worker_id:
            return False
        exp = _ensure_utc(item.lease_expires_at)
        if exp is not None and exp <= now and final_status != "uncertain":
            _reclaim_expired_in_session(s, uid=uid)
            return False
        # No gap between releasing a live lease and recording its outcome.
        # A completed queue item alone is not evidence of a submission.
        if application_entry is not None and final_status != "uncertain":
            if not upsert_application(uid, item.job_id, application_entry, portal=item.portal, session=s):
                return False
        item.status = final_status
        item.last_error = error_message
        item.lease_owner = None
        item.lease_expires_at = None
        if requeue_on_shutdown and final_status == "queued" and item.attempts > 0:
            item.attempts -= 1
        if final_status == "uncertain":
            _mark_application_uncertain_in_session(
                s,
                uid,
                item.job_id,
                item.portal,
                error_message or "Interrupted or uncertain application state.",
                payload=item.payload_json,
                dry_run=dry_run,
                applied_at=applied_at,
                proof_screenshot=proof_screenshot,
                source_workflow=item.source_workflow,
                path=path,
                attempt_state=attempt_state,
            )
        return True


def generate_historical_reconciliation_report(uid: str) -> Dict[str, Any]:
    """Read-only correlation of uncertain live queue attempts, shutdown errors, and overwritten Dry-Run records."""
    ensure_user_migrated(uid)
    with get_session() as s:
        q_rows = s.execute(select(JobQueueItem).where(JobQueueItem.user_id == uid)).scalars().all()
        app_rows = s.execute(select(ApplicationRecord).where(ApplicationRecord.user_id == uid)).scalars().all()
        app_by_id = {r.job_id: r for r in app_rows}

        now = utc_now()
        uncertain_live_queue = [
            r for r in q_rows if r.status == "uncertain" and not bool((r.payload_json or {}).get("dry_run", True))
        ]
        uncertain_all_queue = [r for r in q_rows if r.status == "uncertain"]
        leased_job_ids = {r.job_id for r in q_rows if r.status == "leased"}

        try:
            from src.core.profile_repository import ProfileRepository
            from src.core.search_preferences import keywords as _cfg_keywords
            _repo = ProfileRepository()
            _profile = _repo.load()
            _excluded = _repo.get_excluded_companies()
            _keywords = [k.strip().lower() for k in _cfg_keywords() if k and k.strip()]
            _target_locs = [str(x).strip().lower() for x in (_profile.get("preferences", {}).get("target_locations") or []) if x]
        except Exception:
            _excluded = []
            _keywords = []
            _target_locs = []

        historically_incorrect_7d = []
        currently_recoverable_30d = []
        aged_out_over_30d = []
        unknown_age_7d_expired = []
        for r in q_rows:
            if r.status != "expired":
                continue
            payload = dict(r.payload_json or {})
            base_age = payload.get("age_days")
            date_unknown = bool(payload.get("date_unknown"))
            err_l = str(r.last_error or "").lower()
            is_7d_bug = ("7d limit" in err_l or "> 7d" in err_l)
            if not is_7d_bug:
                continue
            if date_unknown or base_age is None:
                unknown_age_7d_expired.append(r)
                continue
            try:
                base_age_f = float(base_age)
            except (TypeError, ValueError):
                unknown_age_7d_expired.append(r)
                continue
            if base_age_f > 30.0:
                continue

            historically_incorrect_7d.append(r)
            obs_dt = _ensure_utc(r.created_at)
            if obs_dt is None:
                unknown_age_7d_expired.append(r)
                continue
            elapsed_days = max(0.0, (now - obs_dt).total_seconds() / 86400.0)
            current_est_age = base_age_f + elapsed_days
            if current_est_age > 30.0:
                aged_out_over_30d.append(r)
                continue

            # Revalidate canonical ledger, active lease, and current preferences without mutating records
            if r.job_id in leased_job_ids:
                continue
            app_rec = app_by_id.get(r.job_id)
            if app_rec is not None:
                st_l = (app_rec.status or "").strip().lower()
                if bool(app_rec.uncertain) or st_l == "uncertain":
                    continue
                if (not bool(app_rec.dry_run)) and st_l in ("applied", "submitted"):
                    continue
                if (app_rec.path or "").strip().lower() == "already_applied":
                    continue
            comp = str(r.company or payload.get("company") or "")
            if _excluded and any(ex.lower() in comp.lower() for ex in _excluded if ex):
                continue
            if _keywords:
                hay = f"{r.title or payload.get('title', '')} {r.url or payload.get('url', '')}".lower()
                if not any(all(tok in hay for tok in kw.split()) for kw in _keywords):
                    continue
            if _target_locs:
                loc_l = str(r.location or payload.get("location") or "").lower()
                if loc_l and not any(tl in loc_l for tl in _target_locs):
                    continue
            currently_recoverable_30d.append(r)

        uncertain_apps = [r for r in app_rows if bool(r.uncertain) or (r.status or "").strip().lower() == "uncertain"]
        uncertain_quota_apps = [
            r for r in uncertain_apps
            if "quota" in str(r.error_message or "").lower()
        ]
        shutdown_failed_apps = [
            r for r in app_rows if "cannot schedule new futures after shutdown" in str(r.error_message or "").lower()
        ]
        verified_overwritten = [
            r
            for r in shutdown_failed_apps
            if any(
                (h.get("status") in ("applied", "submitted") and h.get("dry_run"))
                for h in ((r.extra_json or {}).get("previous_history") or [])
            )
        ]
        untracked_shutdown_dry_run = [
            r
            for r in shutdown_failed_apps
            if r not in verified_overwritten and bool(r.dry_run)
        ]

        return {
            "uncertain_live_queue_count": len(uncertain_live_queue),
            "uncertain_total_queue_count": len(uncertain_all_queue),
            "uncertain_live_with_app_record": sum(1 for r in uncertain_live_queue if r.job_id in app_by_id),
            "uncertain_quota_banner_count": len(uncertain_quota_apps),
            "uncertain_other_count": len(uncertain_apps) - len(uncertain_quota_apps),
            "incorrectly_expired_within_30d_count": len(historically_incorrect_7d),
            "currently_recoverable_within_30d_count": len(currently_recoverable_30d),
            "aged_out_over_30d_count": len(aged_out_over_30d),
            "unknown_age_expired_count": len(unknown_age_7d_expired),
            "shutdown_failed_count": len(shutdown_failed_apps),
            "verified_overwritten_dry_run_count": len(verified_overwritten),
            "potential_untracked_overwrites_count": len(untracked_shutdown_dry_run),
            "recovery_candidates": {
                "requeue_expired_within_30d": len(currently_recoverable_30d),
                "manual_reconcile_uncertain": len(uncertain_all_queue),
                "manual_review_shutdown_errors": len(shutdown_failed_apps),
            },
            "recovery_limitations": (
                "Pre-Phase-2.4.3 shutdown overwrites lacked extra_json.previous_history; "
                "distinguishing newly failed vs overwritten Dry-Run records requires backup/log correlation. "
                "Uncertain attempts require screenshot/portal verification before any retry."
            ),
            "recovery_action_required": "Manual review via /api/jobs/reconcile; no automatic live retries or mutations.",
        }


def reconcile_uncertain_job(uid: str, job_id: str, resolution: str = "mark_failed") -> bool:
    """Explicitly reconcile an uncertain application/queue entry so it is safe to retry or close.

    Only records already flagged as uncertain can be reconciled here; confirmed applied or plain
    failed records are rejected to prevent accidental status overrides.
    """
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        rec = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if rec is None or not (rec.uncertain or rec.status == "uncertain"):
            return False
        if resolution == "mark_applied":
            rec.status = "applied"
            rec.uncertain = False
            rec.dry_run = False
            q_target = "completed"
            _delete_pending_question_in_session(s, uid, job_id)
        else:
            rec.status = "failed"
            rec.uncertain = False
            q_target = "failed"
        if isinstance(rec.extra_json, dict):
            updated_extra = dict(rec.extra_json)
            updated_extra.pop("uncertain", None)
            updated_extra["status"] = rec.status
            rec.extra_json = updated_extra
        q_rows = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.job_id == job_id,
                JobQueueItem.status == "uncertain",
            )
        ).scalars().all()
        for q in q_rows:
            q.status = q_target
        return True


def list_queue_items(uid: str, statuses: Optional[Tuple[str, ...]] = None) -> List[Dict[str, Any]]:
    ensure_user_migrated(uid)
    with get_session() as s:
        stmt = select(JobQueueItem).where(JobQueueItem.user_id == uid)
        if statuses:
            stmt = stmt.where(JobQueueItem.status.in_(statuses))
        stmt = stmt.order_by(JobQueueItem.priority.desc(), JobQueueItem.created_at.asc())
        rows = s.execute(stmt).scalars().all()
        return [_queue_item_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Pending Questions
# ---------------------------------------------------------------------------
def load_pending_questions(uid: str) -> Dict[str, Dict[str, Any]]:
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        confirmed_live_ids = set(
            s.execute(
                select(ApplicationRecord.job_id).where(
                    ApplicationRecord.user_id == uid,
                    ApplicationRecord.dry_run.is_(False),
                    ApplicationRecord.uncertain.is_(False),
                    ApplicationRecord.status.in_(("applied", "submitted")),
                )
            ).scalars().all()
        )
        rows = s.execute(
            select(PendingQuestionRecord).where(PendingQuestionRecord.user_id == uid)
        ).scalars().all()
        result: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if r.job_id in confirmed_live_ids:
                s.delete(r)
                continue
            result[r.job_id] = {
                "job_id": r.job_id,
                "title": r.title,
                "company": r.company,
                "url": r.url,
                "location": r.location,
                "question": r.question,
                "choices": list(r.choices_json or []),
                "proof_screenshot": r.proof_screenshot,
                "status": r.status,
                "detected_at": r.detected_at,
            }
        return result


def upsert_pending_question(uid: str, job_id: str, entry: Dict[str, Any]) -> None:
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        app_row = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if _is_confirmed_live_record(app_row) and not (app_row and app_row.uncertain):
            _delete_pending_question_in_session(s, uid, job_id)
            return

        rec = s.execute(
            select(PendingQuestionRecord).where(
                PendingQuestionRecord.user_id == uid,
                PendingQuestionRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if rec is None:
            s.add(
                PendingQuestionRecord(
                    user_id=uid,
                    job_id=job_id,
                    title=str(entry.get("title", ""))[:256],
                    company=str(entry.get("company", ""))[:256],
                    url=str(entry.get("url", "")),
                    location=str(entry.get("location", ""))[:256],
                    question=str(entry.get("question", "")),
                    choices_json=list(entry.get("choices") or []),
                    proof_screenshot=entry.get("proof_screenshot"),
                    status=str(entry.get("status", "pending_candidate_answer")),
                    detected_at=str(entry.get("detected_at", "")),
                )
            )
        else:
            rec.title = str(entry.get("title", rec.title))[:256]
            rec.company = str(entry.get("company", rec.company))[:256]
            rec.url = str(entry.get("url", rec.url))
            rec.location = str(entry.get("location", rec.location))[:256]
            rec.question = str(entry.get("question", rec.question))
            rec.choices_json = list(entry.get("choices") or [])
            rec.proof_screenshot = entry.get("proof_screenshot")
            rec.status = str(entry.get("status", rec.status))
            rec.detected_at = str(entry.get("detected_at", rec.detected_at))


def delete_pending_question(uid: str, job_id: str) -> bool:
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        rec = s.execute(
            select(PendingQuestionRecord).where(
                PendingQuestionRecord.user_id == uid,
                PendingQuestionRecord.job_id == job_id,
            )
        ).scalar_one_or_none()
        if rec is None:
            return False
        s.delete(rec)
        return True


# ---------------------------------------------------------------------------
# Cron State
# ---------------------------------------------------------------------------
def load_cron_state(uid: str) -> Optional[Dict[str, Any]]:
    ensure_user_migrated(uid)
    with get_session() as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None:
            return None
        return {
            "user_id": rec.user_id,
            "is_running": rec.is_running,
            "dry_run": rec.dry_run,
            "active_portals": list(rec.active_portals_json or ["naukri"]),
            "last_run": rec.last_run,
            "next_run": rec.next_run,
            "total_cycles": rec.total_cycles,
            "latest_summary": rec.latest_summary_json,
        }


def save_cron_state(uid: str, state: Dict[str, Any]) -> None:
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None:
            rec = CronStateRecord(user_id=uid)
            s.add(rec)
        if "is_running" in state:
            rec.is_running = bool(state["is_running"])
        if "dry_run" in state and state["dry_run"] is not None:
            rec.dry_run = bool(state["dry_run"])
        if "active_portals" in state and state["active_portals"] is not None:
            rec.active_portals_json = list(state["active_portals"])
        if "last_run" in state:
            rec.last_run = state["last_run"]
        if "next_run" in state:
            rec.next_run = state["next_run"]
        if "total_cycles" in state:
            rec.total_cycles = int(state["total_cycles"] or 0)
        if "latest_summary" in state:
            # Preserve discovery_state and quota_state across scheduler history updates.
            existing_summary = rec.latest_summary_json if isinstance(rec.latest_summary_json, dict) else {}
            new_summary = dict(state["latest_summary"]) if isinstance(state["latest_summary"], dict) else {}
            for preserved_key in ("discovery_state", "quota_state"):
                if preserved_key in existing_summary and preserved_key not in new_summary:
                    new_summary[preserved_key] = existing_summary[preserved_key]
            has_preserved = any(k in new_summary for k in ("discovery_state", "quota_state"))
            rec.latest_summary_json = new_summary if (state["latest_summary"] is not None or has_preserved) else None


def get_queue_summary(uid: str) -> Dict[str, Any]:
    """Return persistent queue and application counts for the dashboard."""
    ensure_user_migrated(uid)
    with get_session() as s:
        q_rows = s.execute(select(JobQueueItem).where(JobQueueItem.user_id == uid)).scalars().all()
        app_rows = s.execute(select(ApplicationRecord).where(ApplicationRecord.user_id == uid)).scalars().all()
        cron_rec = s.get(CronStateRecord, uid)

        queued_rows = [r for r in q_rows if r.status == "queued"]
        queued = len(queued_rows)
        queued_live = sum(1 for r in queued_rows if not bool((r.payload_json or {}).get("dry_run", True)))
        queued_dry_run = queued - queued_live
        deferred = sum(1 for r in q_rows if r.status == "deferred")
        processing = sum(1 for r in q_rows if r.status == "leased")
        expired = sum(1 for r in q_rows if r.status == "expired")

        def _is_uncertain(r: ApplicationRecord) -> bool:
            return bool(r.uncertain) or ((r.status or "").strip().lower() == "uncertain")

        def _is_already_applied_path(r: ApplicationRecord) -> bool:
            return (r.path or "").strip().lower() == "already_applied"

        confirmed_live = sum(
            1
            for r in app_rows
            if _is_confirmed_live_record(r) and (not _is_uncertain(r)) and (not _is_already_applied_path(r))
        )
        already_applied_count = sum(
            1
            for r in app_rows
            if (not _is_uncertain(r))
            and (_is_already_applied_path(r) or (r.status or "").strip().lower() == "skipped")
        )
        dry_run_verified = sum(
            1
            for r in app_rows
            if bool(r.dry_run)
            and (not _is_uncertain(r))
            and (not _is_already_applied_path(r))
            and ((r.status or "").strip().lower() in ("applied", "submitted", "dry_run_verified"))
        )
        dry_run_total = sum(1 for r in app_rows if bool(r.dry_run) and not _is_confirmed_live_record(r))
        uncertain = sum(1 for r in app_rows if _is_uncertain(r))
        failed = sum(
            1
            for r in app_rows
            if (not _is_uncertain(r)) and ((r.status or "").strip().lower() in ("failed", "error"))
        )

        discovery_state = {}
        quota_state = {}
        if cron_rec and isinstance(cron_rec.latest_summary_json, dict):
            discovery_state = dict(cron_rec.latest_summary_json.get("discovery_state") or {})
            quota_state = dict((cron_rec.latest_summary_json.get("quota_state") or {}).get("naukri") or {})

        return {
            "queued": queued,
            "queued_live": queued_live,
            "queued_dry_run": queued_dry_run,
            "deferred": deferred,
            "processing": processing,
            "expired": expired,
            "confirmed_live": confirmed_live,
            "already_applied": already_applied_count,
            "dry_run_verified": dry_run_verified,
            "dry_run": dry_run_total,
            "failed": failed,
            "uncertain": uncertain,
            "discovered": int(discovery_state.get("discovered", 0) or 0),
            "raw_cards_inspected": int(discovery_state.get("raw_cards_inspected", 0) or 0),
            "unique_inspected": int(discovery_state.get("unique_inspected", 0) or 0),
            "eligible": int(discovery_state.get("eligible", 0) or 0),
            "backlog_saturated": bool(discovery_state.get("backlog_saturated", False)),
            "deferred_discovery": bool(discovery_state.get("deferred_discovery", False)),
            "feed_cursor": int(discovery_state.get("feed_cursor", 0) or 0),
            "feed_pages": dict(discovery_state.get("feed_pages") or {}),
            "last_scan_at": discovery_state.get("last_scan_at"),
            "quota_blocked": bool(quota_state.get("blocked", False)),
            "quota_reason": quota_state.get("reason"),
            "quota_blocked_at": quota_state.get("blocked_at"),
            "quota_message": quota_state.get("message"),
        }


def load_discovery_state(uid: str) -> Dict[str, Any]:
    """Load persisted discovery cursor and latest scan counters for uid."""
    state = load_cron_state(uid) or {}
    summary = state.get("latest_summary") or {}
    if isinstance(summary, dict):
        return dict(summary.get("discovery_state") or {})
    return {}


def save_discovery_state(uid: str, discovery_state: Dict[str, Any]) -> None:
    """Persist discovery cursor and latest scan counters in CronStateRecord.latest_summary_json."""
    ensure_user_migrated(uid)
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None:
            rec = CronStateRecord(user_id=uid)
            s.add(rec)
        summary = dict(rec.latest_summary_json or {}) if isinstance(rec.latest_summary_json, dict) else {}
        summary["discovery_state"] = dict(discovery_state or {})
        rec.latest_summary_json = summary


def load_portal_quota_state(uid: str, portal: str = "naukri") -> Dict[str, Any]:
    """Load persistent account-level quota-blocked state for uid and portal."""
    ensure_user_migrated(uid)
    p_key = (portal or "naukri").strip().lower()
    with get_session() as s:
        rec = s.get(CronStateRecord, uid)
        if rec and isinstance(rec.latest_summary_json, dict):
            q_map = rec.latest_summary_json.get("quota_state") or {}
            if isinstance(q_map, dict) and isinstance(q_map.get(p_key), dict):
                return dict(q_map[p_key])
    return {"blocked": False, "notified": False}


def set_portal_quota_blocked(
    uid: str,
    portal: str = "naukri",
    *,
    reason: str = "daily_quota_expired",
    workflow: str = "unknown",
    message: str = "",
) -> Dict[str, Any]:
    """Persist account-level quota-blocked state atomically so all workflows stop live clicks."""
    ensure_user_migrated(uid)
    p_key = (portal or "naukri").strip().lower()
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None:
            rec = CronStateRecord(user_id=uid)
            s.add(rec)
        summary = dict(rec.latest_summary_json or {}) if isinstance(rec.latest_summary_json, dict) else {}
        q_map = dict(summary.get("quota_state") or {}) if isinstance(summary.get("quota_state"), dict) else {}
        prev = dict(q_map.get(p_key) or {}) if isinstance(q_map.get(p_key), dict) else {}
        already_notified = bool(prev.get("blocked")) and bool(prev.get("notified"))
        prev_gen = int(prev.get("generation", 0) or 0)
        entry = {
            "blocked": True,
            "reason": reason,
            "message": message or "Portal daily application quota reached.",
            "workflow": workflow,
            "blocked_at": prev.get("blocked_at") if prev.get("blocked") else utc_now().isoformat(),
            "generation": prev_gen + 1,
            "verify_in_progress": bool(prev.get("verify_in_progress", False)),
            "notified": already_notified,
        }
        q_map[p_key] = entry
        summary["quota_state"] = q_map
        rec.latest_summary_json = summary
        return dict(entry)


def mark_portal_quota_notified(uid: str, portal: str = "naukri") -> None:
    """Record that the user/operator has been notified once for the current quota block."""
    ensure_user_migrated(uid)
    p_key = (portal or "naukri").strip().lower()
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None or not isinstance(rec.latest_summary_json, dict):
            return
        summary = dict(rec.latest_summary_json)
        q_map = dict(summary.get("quota_state") or {})
        if isinstance(q_map.get(p_key), dict):
            cur = dict(q_map[p_key])
            cur["notified"] = True
            q_map[p_key] = cur
            summary["quota_state"] = q_map
            rec.latest_summary_json = summary


def acquire_quota_verify_slot(
    uid: str,
    portal: str = "naukri",
    *,
    owner_id: Optional[str] = None,
) -> Optional[Tuple[int, Optional[str], str]]:
    """Atomically reserve the single account-scoped quota verification slot with unique owner_id."""
    ensure_user_migrated(uid)
    p_key = (portal or "naukri").strip().lower()
    slot_owner = owner_id or f"qv:{uuid.uuid4().hex[:12]}"
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None:
            rec = CronStateRecord(user_id=uid)
            s.add(rec)
        summary = dict(rec.latest_summary_json or {}) if isinstance(rec.latest_summary_json, dict) else {}
        q_map = dict(summary.get("quota_state") or {}) if isinstance(summary.get("quota_state"), dict) else {}
        cur = dict(q_map.get(p_key) or {}) if isinstance(q_map.get(p_key), dict) else {}
        if cur.get("verify_in_progress"):
            return None
        gen = int(cur.get("generation", 0) or 0)
        blocked_at = cur.get("blocked_at")
        cur["verify_in_progress"] = True
        cur["verify_owner"] = slot_owner
        cur["verify_started_at"] = utc_now().isoformat()
        q_map[p_key] = cur
        summary["quota_state"] = q_map
        rec.latest_summary_json = summary
        return (gen, blocked_at, slot_owner)


def release_quota_verify_slot(
    uid: str,
    portal: str = "naukri",
    *,
    owner_id: Optional[str] = None,
) -> bool:
    """Release the verification slot only when owned by owner_id (stale workers cannot clear newer slots)."""
    ensure_user_migrated(uid)
    p_key = (portal or "naukri").strip().lower()
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None or not isinstance(rec.latest_summary_json, dict):
            return False
        summary = dict(rec.latest_summary_json)
        q_map = dict(summary.get("quota_state") or {})
        if isinstance(q_map.get(p_key), dict):
            cur = dict(q_map[p_key])
            if owner_id is not None and cur.get("verify_owner") not in (None, owner_id):
                return False
            cur["verify_in_progress"] = False
            cur.pop("verify_owner", None)
            cur.pop("verify_started_at", None)
            q_map[p_key] = cur
            summary["quota_state"] = q_map
            rec.latest_summary_json = summary
            return True
    return False


def recover_abandoned_quota_verify_slots() -> int:
    """Recover abandoned quota verification slots on startup after exclusive process lock acquisition.

    Preserves blocked, generation, blocked_at, and notified state. Never releases while an active
    worker is registered in-process.
    """
    from src.core.locks import get_active_worker_count

    if get_active_worker_count() > 0:
        return 0
    recovered = 0
    with get_session(immediate=True) as s:
        rows = s.execute(select(CronStateRecord)).scalars().all()
        for rec in rows:
            if not isinstance(rec.latest_summary_json, dict):
                continue
            summary = dict(rec.latest_summary_json)
            q_map = summary.get("quota_state")
            if not isinstance(q_map, dict):
                continue
            updated_q_map = dict(q_map)
            changed = False
            for p_key, raw_q in q_map.items():
                if isinstance(raw_q, dict) and raw_q.get("verify_in_progress"):
                    cur = dict(raw_q)
                    cur["verify_in_progress"] = False
                    cur.pop("verify_owner", None)
                    cur.pop("verify_started_at", None)
                    updated_q_map[p_key] = cur
                    changed = True
                    recovered += 1
            if changed:
                summary["quota_state"] = updated_q_map
                rec.latest_summary_json = summary
    return recovered


def clear_portal_quota_blocked(
    uid: str,
    portal: str = "naukri",
    *,
    verified_by: str = "manual_probe",
    expected_generation: Optional[int] = None,
    expected_blocked_at: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> bool:
    """Clear quota-blocked state only when generation/blocked_at/owner_id still match."""
    ensure_user_migrated(uid)
    p_key = (portal or "naukri").strip().lower()
    with get_session(immediate=True) as s:
        rec = s.get(CronStateRecord, uid)
        if rec is None or not isinstance(rec.latest_summary_json, dict):
            return False
        summary = dict(rec.latest_summary_json)
        q_map = dict(summary.get("quota_state") or {})
        cur = dict(q_map.get(p_key) or {}) if isinstance(q_map.get(p_key), dict) else {}
        if expected_generation is not None and int(cur.get("generation", 0) or 0) != int(expected_generation):
            return False
        if expected_blocked_at is not None and cur.get("blocked_at") != expected_blocked_at:
            return False
        if owner_id is not None and cur.get("verify_owner") not in (None, owner_id):
            return False
        q_map[p_key] = {
            "blocked": False,
            "notified": False,
            "verify_in_progress": False,
            "generation": int(cur.get("generation", 0) or 0),
            "cleared_at": utc_now().isoformat(),
            "verified_by": verified_by,
        }
        summary["quota_state"] = q_map
        rec.latest_summary_json = summary
        return True


def list_active_cron_users() -> List[Dict[str, Any]]:
    """Return all users whose persisted cron_state.is_running is True for startup recovery."""
    with get_session() as s:
        rows = s.execute(
            select(CronStateRecord).where(CronStateRecord.is_running.is_(True))
        ).scalars().all()
        return [
            {
                "user_id": r.user_id,
                "dry_run": r.dry_run,
                "active_portals": list(r.active_portals_json or ["naukri"]),
                "last_run": r.last_run,
                "next_run": r.next_run,
                "total_cycles": r.total_cycles,
            }
            for r in rows
        ]
