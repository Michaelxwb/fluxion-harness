"""Adjudication capability + audit fields + run unattended (mss-command-inspector-integration).

合并自原 `adjudication_fields` 与 `run_unattended` 两份迁移，接在 `0070_runtime_pg_io_control_schema`
之后（其后仅剩 0072 skill 风险迁移，审核列的这次变更仍是本段最早的一步）：

- `control.mcp_server` gains `capabilities`: per-server capability declarations
  (`[{"role":"COMMAND_ADJUDICATOR","tool":...,"request_map":...,"verdict_paths":...}]`).
  NOT NULL default empty array; never carries secrets.
- `runtime.tool_call_audit` gains three nullable columns recording the adjudication:
  `adjudication_decision`, `adjudicator_ref`, `final_command_hash`. Legacy rows stay NULL
  ("not adjudicated"), never backfilled. Plus `(tenant_id, adjudication_decision)` index.
- `runtime.run_record` gains `unattended`: marks 定时/CI/批处理 runs so the command
  adjudicator denies high-risk commands instead of suspending for human review (FEAT-06).
  NOT NULL default false; legacy rows stay attended, never backfilled.

Reversible: downgrade drops the columns and the index.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0071"
# 接在 0070 之后（本分支原 0067 与 main 的 0067_task_execution_trace_id 撞号，合并时改挂到链尾 0070 之后）。
down_revision = "0070"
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
    op.drop_index(
        "ix_tool_call_audit_tenant_adjudication",
        table_name="tool_call_audit",
        schema=RUNTIME,
    )
    op.drop_column("tool_call_audit", "final_command_hash", schema=RUNTIME)
    op.drop_column("tool_call_audit", "adjudicator_ref", schema=RUNTIME)
    op.drop_column("tool_call_audit", "adjudication_decision", schema=RUNTIME)
    op.drop_column("mcp_server", "capabilities", schema=CONTROL)
