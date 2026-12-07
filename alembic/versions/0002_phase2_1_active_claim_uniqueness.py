"""Phase 2.1: enforce partial unique index on active job_queue claims.

Revision ID: 0002_phase2_1_active_claim_uniqueness
Revises: 0001_phase2_initial
Create Date: 2026-12-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_phase2_1_active_claim_uniqueness"
down_revision: Union[str, None] = "0001_phase2_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Mark any pre-existing duplicate active rows as failed before creating the unique index
    # so upgrades on existing databases never fail due to historical duplicates.
    op.execute(
        sa.text(
            """
            UPDATE job_queue
            SET status = 'failed',
                last_error = COALESCE(last_error, 'Superseded during Phase 2.1 unique index migration')
            WHERE status IN ('queued', 'leased')
              AND id NOT IN (
                  SELECT MAX(id)
                  FROM job_queue
                  WHERE status IN ('queued', 'leased')
                  GROUP BY user_id, job_id
              )
            """
        )
    )
    op.create_index(
        "uq_job_queue_active_user_job",
        "job_queue",
        ["user_id", "job_id"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'leased')"),
        postgresql_where=sa.text("status IN ('queued', 'leased')"),
    )


def downgrade() -> None:
    op.drop_index("uq_job_queue_active_user_job", table_name="job_queue")
