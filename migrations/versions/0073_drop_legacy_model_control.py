"""TASK-007: 删除旧 PG 模型实时控制三表（Redis Lua 为唯一实时控制事实源）。"""

from __future__ import annotations

from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None

TABLES = ("model_call_lease", "model_dispatch_state", "model_capacity")


def upgrade() -> None:
    for table in TABLES:
        op.drop_table(table, schema="runtime")


def downgrade() -> None:
    raise RuntimeError(
        "LEGACY_MODEL_CONTROL_DROP_IS_IRREVERSIBLE: 旧实时容量/调度/租约表随直接升级删除，"
        "回退请恢复维护窗口备份并同时回退 Redis 控制面版本"
    )
