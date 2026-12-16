"""TASK-015: HOT-friendly running indexes, fillfactor and drop last_checkpoint_id."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
TASK = "task"


def upgrade() -> None:
    op.execute("ALTER TABLE runtime.run_record SET (fillfactor = 80)")
    op.execute("ALTER TABLE task.task_execution SET (fillfactor = 80)")
    op.drop_index(
        "ix_run_record_running_lease_until", table_name="run_record", schema=RUNTIME
    )
    op.create_index(
        "ix_run_record_running",
        "run_record",
        ["id"],
        schema=RUNTIME,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.drop_index(
        "ix_task_execution_running_lease_until", table_name="task_execution", schema=TASK
    )
    op.create_index(
        "ix_task_execution_running",
        "task_execution",
        ["id"],
        schema=TASK,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.drop_column("task_execution", "last_checkpoint_id", schema=TASK)


def downgrade() -> None:
    op.add_column(
        "task_execution",
        sa.Column("last_checkpoint_id", sa.Uuid()),
        schema=TASK,
    )
    op.drop_index(
        "ix_task_execution_running", table_name="task_execution", schema=TASK
    )
    op.create_index(
        "ix_task_execution_running_lease_until",
        "task_execution",
        ["lease_until"],
        schema=TASK,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.drop_index("ix_run_record_running", table_name="run_record", schema=RUNTIME)
    op.create_index(
        "ix_run_record_running_lease_until",
        "run_record",
        ["lease_until"],
        schema=RUNTIME,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.execute("ALTER TABLE runtime.run_record RESET (fillfactor)")
    op.execute("ALTER TABLE task.task_execution RESET (fillfactor)")
