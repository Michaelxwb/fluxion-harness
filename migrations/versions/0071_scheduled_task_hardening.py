"""Scheduled-task hardening schema: fire claim lease columns and bounded bad-row lookup."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

TASK = "task"


def upgrade() -> None:
    op.add_column(
        "task_schedule",
        sa.Column("fire_lease_owner", sa.String(length=128), nullable=True),
        schema=TASK,
    )
    op.add_column(
        "task_schedule",
        sa.Column("fire_lease_until", sa.DateTime(timezone=True), nullable=True),
        schema=TASK,
    )
    op.create_index(
        "ix_task_schedule_invalid",
        "task_schedule",
        ["next_fire_at", "tenant_id"],
        schema=TASK,
        postgresql_where=sa.text(
            "status = 'ACTIVE' AND is_deleted = false AND current_revision_id IS NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_task_schedule_invalid", table_name="task_schedule", schema=TASK)
    op.drop_column("task_schedule", "fire_lease_until", schema=TASK)
    op.drop_column("task_schedule", "fire_lease_owner", schema=TASK)
