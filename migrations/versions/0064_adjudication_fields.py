"""Adjudication capability + audit fields (mss-command-inspector-integration TASK-002).

- `control.mcp_server` gains `capabilities`: per-server capability declarations
  (`[{"role":"COMMAND_ADJUDICATOR","tool":...,"request_map":...,"verdict_paths":...}]`).
  NOT NULL default empty array; never carries secrets.
- `runtime.tool_call_audit` gains three nullable columns recording the adjudication:
  `adjudication_decision`, `adjudicator_ref`, `final_command_hash`. Legacy rows stay NULL
  ("not adjudicated"), never backfilled.

Reversible: downgrade drops the columns and the index.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

CONTROL = "control"
RUNTIME = "runtime"


def upgrade() -> None:
    op.add_column(
        "mcp_server",
        sa.Column(
            "capabilities",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        schema=CONTROL,
    )
    op.add_column(
        "tool_call_audit",
        sa.Column("adjudication_decision", sa.String(16), nullable=True),
        schema=RUNTIME,
    )
    op.add_column(
        "tool_call_audit",
        sa.Column("adjudicator_ref", sa.String(256), nullable=True),
        schema=RUNTIME,
    )
    op.add_column(
        "tool_call_audit",
        sa.Column("final_command_hash", sa.String(128), nullable=True),
        schema=RUNTIME,
    )
    op.create_index(
        "ix_tool_call_audit_tenant_adjudication",
        "tool_call_audit",
        ["tenant_id", "adjudication_decision"],
        schema=RUNTIME,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_tool_call_audit_tenant_adjudication",
        table_name="tool_call_audit",
        schema=RUNTIME,
    )
    op.drop_column("tool_call_audit", "final_command_hash", schema=RUNTIME)
    op.drop_column("tool_call_audit", "adjudicator_ref", schema=RUNTIME)
    op.drop_column("tool_call_audit", "adjudication_decision", schema=RUNTIME)
    op.drop_column("mcp_server", "capabilities", schema=CONTROL)
