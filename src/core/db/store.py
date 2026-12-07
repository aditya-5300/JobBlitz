"""Transactional SQLite/SQLAlchemy store for applications, job queue leases, pending questions, and cron state."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
import shutil
import threading

from sqlalchemy import select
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
) -> bool:
    """Atomically insert/update an application record, separating dry-run and live states."""
    ensure_user_migrated(uid)
    entry_dry = bool(entry.get("dry_run", True))
    entry_status = str(entry.get("status", "failed"))[:32]
    entry_uncertain = bool(entry.get("uncertain", False)) or entry_status == "uncertain"
    is_confirmed_live_write = (not entry_dry) and (entry_status in ("applied", "submitted")) and (not entry_uncertain)

    with get_session(immediate=True) as s:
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
        elif rec.status in ("applied", "submitted") and rec.dry_run:
            # A prior dry-run success must not block/hide subsequent Live Mode outcomes (including failures),
            # while a dry-run 'failed' write still cannot downgrade a prior dry-run 'applied' record.
            if entry_dry and entry_status not in ("applied", "submitted"):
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


def delete_applications(uid: str, job_ids: Iterable[str]) -> List[str]:
    """Delete applications and any queued/leased work items for those job_ids."""
    ensure_user_migrated(uid)
    targets = [str(j) for j in job_ids if j]
    if not targets:
        return []
    removed: List[str] = []
    with get_session(immediate=True) as s:
        rows = s.execute(
            select(ApplicationRecord).where(
                ApplicationRecord.user_id == uid,
                ApplicationRecord.job_id.in_(targets),
            )
        ).scalars().all()
        for r in rows:
            removed.append(r.job_id)
            s.delete(r)

        q_rows = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.job_id.in_(targets),
                JobQueueItem.status.in_(("queued", "leased")),
            )
        ).scalars().all()
        for q in q_rows:
            s.delete(q)
    return removed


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
) -> None:
    """Ensure interrupted live/ambiguous submissions are flagged uncertain until reconciled."""
    rec = s.execute(
        select(ApplicationRecord).where(
            ApplicationRecord.user_id == uid,
            ApplicationRecord.job_id == job_id,
        )
    ).scalar_one_or_none()
    if rec is None:
        job_data = dict(payload or {})
        job_data.update(
            {
                "job_id": job_id,
                "source": portal,
                "status": "uncertain",
                "uncertain": True,
                "dry_run": bool(job_data.get("dry_run", False)),
                "error_message": reason,
                "message": reason,
            }
        )
        s.add(_build_app_record(uid, job_id, job_data, portal=portal))
        return

    if _is_confirmed_live_record(rec):
        return
    rec.status = "uncertain"
    rec.uncertain = True
    rec.error_message = reason
    rec.message = reason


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


def enqueue_job(
    uid: str,
    job_id: str,
    portal: str = "naukri",
    source_workflow: str = "batch_apply",
    payload: Optional[Dict[str, Any]] = None,
    priority: int = 0,
    dry_run: Optional[bool] = None,
) -> Dict[str, Any]:
    """Deduplicated enqueue into SQLite job_queue, respecting dry-run vs live separation."""
    ensure_user_migrated(uid)
    job_payload = dict(payload or {})
    effective_dry = bool(job_payload.get("dry_run", True)) if dry_run is None else bool(dry_run)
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
            return {"enqueued": False, "reason": "already_applied_or_uncertain"}

        # Partial unique index uq_job_queue_active_user_job backs this check at the database level
        # so two concurrent workers can never both insert active claims for the same job.
        active_q = s.execute(
            select(JobQueueItem).where(
                JobQueueItem.user_id == uid,
                JobQueueItem.job_id == job_id,
                JobQueueItem.status.in_(("queued", "leased")),
            )
        ).scalar_one_or_none()
        if active_q is not None:
            if priority > active_q.priority and active_q.status == "queued":
                active_q.priority = priority
            return {"enqueued": False, "reason": "already_queued_or_leased", "queue_id": active_q.id}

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
            priority=priority,
            attempts=0,
            max_attempts=3,
        )
        s.add(item)
        try:
            s.flush()
        except IntegrityError:
            s.rollback()
            return {"enqueued": False, "reason": "already_queued_or_leased"}
        return {"enqueued": True, "queue_id": item.id}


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
    }


def claim_next_job(
    uid: str,
    worker_id: str,
    lease_seconds: int = 300,
    source_workflow: Optional[str] = None,
    portal: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically claim the next queued job for uid and acquire a job-level lease."""
    ensure_user_migrated(uid)
    now = utc_now()
    with get_session(immediate=True) as s:
        _reclaim_expired_in_session(s, uid=uid)
        stmt = (
            select(JobQueueItem)
            .where(JobQueueItem.user_id == uid, JobQueueItem.status == "queued")
            .order_by(JobQueueItem.priority.desc(), JobQueueItem.created_at.asc(), JobQueueItem.id.asc())
            .limit(1)
        )
        if source_workflow:
            stmt = stmt.where(JobQueueItem.source_workflow == source_workflow)
        if portal:
            stmt = stmt.where(JobQueueItem.portal == portal)
        item = s.execute(stmt).scalar_one_or_none()
        if item is None:
            return None
        item.status = "leased"
        item.lease_owner = worker_id
        item.claimed_at = now
        item.lease_expires_at = now + timedelta(seconds=lease_seconds)
        item.attempts += 1
        s.flush()
        return _queue_item_to_dict(item)


def claim_specific_job(
    uid: str,
    job_id: str,
    worker_id: str,
    lease_seconds: int = 300,
    portal: str = "naukri",
    source_workflow: str = "resolve_question",
    payload: Optional[Dict[str, Any]] = None,
    dry_run: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically claim a specific job_id without blocking other jobs."""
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
        if active is not None:
            if active.status == "leased" and active.lease_owner != worker_id:
                return None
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
    """Return (status_code, user_message) explaining why a job cannot be claimed right now."""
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
            if app_row.status in ("applied", "submitted") and ((not app_row.dry_run) or dry_run):
                return (
                    "already_applied",
                    "This job application has already been successfully submitted and verified. No further action is required.",
                )

    return (
        "busy_job",
        "Another workflow is currently applying to this job. Please try again later.",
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
        item.status = final_status
        item.last_error = error_message
        item.lease_owner = None
        item.lease_expires_at = None
        if final_status == "uncertain":
            _mark_application_uncertain_in_session(
                s,
                uid,
                item.job_id,
                item.portal,
                error_message or "Interrupted or uncertain application state.",
                payload=item.payload_json,
            )
        return True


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
            rec.latest_summary_json = state["latest_summary"]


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
