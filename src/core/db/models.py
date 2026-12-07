"""SQLAlchemy 2.x models for Phase 2 persistent ledger, job queue, pending questions, and cron state.

Designed with standard SQL types and explicit constraints for SQLite WAL today
and seamless PostgreSQL compatibility in future deployments.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ApplicationRecord(Base):
    __tablename__ = "applications"
    __table_args__ = (
        UniqueConstraint("user_id", "job_id", name="uq_applications_user_job"),
        Index("ix_applications_user_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    portal: Mapped[str] = mapped_column(String(32), nullable=False, default="naukri")
    title: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    company: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    location: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    age_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    date_posted_str: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="failed")
    path: Mapped[str] = mapped_column(String(64), nullable=False, default="unknown")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    uncertain: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    proof_screenshot: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    applied_at: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    extra_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class JobQueueItem(Base):
    __tablename__ = "job_queue"
    __table_args__ = (
        Index("ix_job_queue_user_status_prio", "user_id", "status", "priority", "created_at"),
        Index("ix_job_queue_user_job", "user_id", "job_id"),
        Index(
            "uq_job_queue_active_user_job",
            "user_id",
            "job_id",
            unique=True,
            sqlite_where=text("status IN ('queued', 'leased')"),
            postgresql_where=text("status IN ('queued', 'leased')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    portal: Mapped[str] = mapped_column(String(32), nullable=False, default="naukri")
    source_workflow: Mapped[str] = mapped_column(String(32), nullable=False, default="batch_apply")
    title: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    company: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    location: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    payload_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    lease_owner: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class PendingQuestionRecord(Base):
    __tablename__ = "pending_questions"
    __table_args__ = (
        UniqueConstraint("user_id", "job_id", name="uq_pending_questions_user_job"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    company: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    location: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    question: Mapped[str] = mapped_column(Text, nullable=False, default="")
    choices_json: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    proof_screenshot: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(64), nullable=False, default="pending_candidate_answer")
    detected_at: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class CronStateRecord(Base):
    __tablename__ = "cron_state"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    is_running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    active_portals_json: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    last_run: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    next_run: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    total_cycles: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latest_summary_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
