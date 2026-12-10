"""Run unattended flag (mss-command-inspector-integration TASK-009).

`runtime.run_record` gains `unattended`: marks 定时/CI/批处理 runs so the command
adjudicator denies high-risk commands instead of suspending for human review
(FEAT-06). NOT NULL default false; legacy rows stay attended, never backfilled.

Reversible: downgrade drops the column.
"""

import sqlalchemy as sa
from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None

RUNTIME = "runtime"


def upgrade() -> None:
    op.add_column(
        "run_record",
        sa.Column(
            "unattended",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        schema=RUNTIME,
    )


def downgrade() -> None:
    op.drop_column("run_record", "unattended", schema=RUNTIME)
