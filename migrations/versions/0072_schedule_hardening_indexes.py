"""Scheduled-task hardening draft retention partial index (EXPLAIN-backed)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

TASK = "task"
INDEX_NAME = "ix_task_schedule_draft_retention"


def upgrade() -> None:
    op.create_index(
        INDEX_NAME,
        "task_schedule_draft",
        ["tenant_id", "status", "expires_at"],
        schema=TASK,
        postgresql_where=sa.text(
            "is_deleted = false AND status IN ('PENDING', 'EXPIRED', 'CANCELLED', 'REJECTED')"
        ),
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="task_schedule_draft", schema=TASK)
