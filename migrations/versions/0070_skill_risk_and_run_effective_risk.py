"""Skill risk level + run effective risk + audit risk dimension.

接在审核迁移 `0069_adjudication_consolidated` 之后（审核相关迁移保持在迁移链末尾）：

- `control.skill` gains `risk_level`: NOT NULL default `'normal'`（PostgreSQL `ADD COLUMN ...
  DEFAULT` 自动回填存量行）；应用层只接受 `high`/`normal`。
- `runtime.run_record` gains `effective_risk`: nullable `String(16)`；`NULL` = 尚未调用任何
  skill（前向窗口未开）；运行期只升不降。
- `runtime.tool_call_audit` gains `risk_level`: nullable `String(16)`；`NULL` = 未审核
  （legacy/非 external），与 `adjudication_decision` 的 NULL 语义一致。

Reversible: downgrade drops the columns in reverse order.
"""

import sqlalchemy as sa
from alembic import op

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None

CONTROL = "control"
RUNTIME = "runtime"


def upgrade() -> None:
    op.add_column(
        "skill",
        sa.Column(
            "risk_level",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'normal'"),
        ),
        schema=CONTROL,
    )
    op.add_column(
        "run_record",
        sa.Column("effective_risk", sa.String(16), nullable=True),
        schema=RUNTIME,
    )
    op.add_column(
        "tool_call_audit",
        sa.Column("risk_level", sa.String(16), nullable=True),
        schema=RUNTIME,
    )


def downgrade() -> None:
    op.drop_column("tool_call_audit", "risk_level", schema=RUNTIME)
    op.drop_column("run_record", "effective_risk", schema=RUNTIME)
    op.drop_column("skill", "risk_level", schema=CONTROL)
