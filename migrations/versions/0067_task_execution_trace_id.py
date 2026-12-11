"""Assign a stable Trace ID to each new background execution."""

import sqlalchemy as sa
from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add the default separately so existing rows retain their original trace evidence.
    op.add_column("task_execution", sa.Column("trace_id", sa.String(64)), schema="task")
    op.alter_column(
        "task_execution", "trace_id", schema="task",
        existing_type=sa.String(64), server_default=sa.text("gen_random_uuid()::text"),
    )


def downgrade() -> None:
    op.drop_column("task_execution", "trace_id", schema="task")
