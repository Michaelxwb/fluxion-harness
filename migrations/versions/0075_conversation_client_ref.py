"""Conversation gains `client_ref` (upstream-local session id) + partial unique index.

- `runtime.conversation` gains `client_ref`: nullable `String(256)`；`NULL` = 旧会话/未携带该键的
  入口（历史数据不写值，天然兼容）。
- 部分唯一索引 `(tenant_id, client_ref) WHERE is_deleted = false`：同租户内一个活跃会话只对应
  一个 client_ref；软删后可复用同一 client_ref（与 `external_thread_id`/`channel_upload` 的
  活跃唯一处理风格一致）。`client_ref IS NULL` 不参与唯一约束。

Reversible: downgrade drops the index then the column.
"""

import sqlalchemy as sa
from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
INDEX = "uq_conversation_tenant_client_ref"


def upgrade() -> None:
    op.add_column(
        "conversation",
        sa.Column("client_ref", sa.String(256), nullable=True),
        schema=RUNTIME,
    )
    op.create_index(
        INDEX,
        "conversation",
        ["tenant_id", "client_ref"],
        unique=True,
        schema=RUNTIME,
        postgresql_where=sa.text("is_deleted = false"),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="conversation", schema=RUNTIME)
    op.drop_column("conversation", "client_ref", schema=RUNTIME)
