"""Add HUMAN_INPUT_RESOLVED to the canonical history partial index."""

import sqlalchemy as sa
from alembic import op

revision = "0064_human_input_index"
down_revision = "0064"
branch_labels = None
depends_on = None

INDEX = "ix_canonical_event_history"
TEMP_INDEX = f"{INDEX}__new"
OLD_INDEX = f"{INDEX}__old"
#: 0061 的旧谓词：新增 HUMAN_INPUT_RESOLVED 之前的事实集合。降级必须显式回到这里，
#: 不能靠 `[:-1]` 猜——那会删掉 TOOL_SUBMISSION_FAILED，反而保留新增类型。
OLD_EVENT_TYPES = (
    "USER_MESSAGE",
    "ASSISTANT_MESSAGE",
    "MEMORY_CONFIRMATION_RESOLVED",
    "TOOL_CALL",
    "ASSISTANT_TURN",
    "TOOL_TASK_ACCEPTED",
    "BACKGROUND_RESULT",
    "TOOL_SUBMISSION_FAILED",
)
NEW_EVENT_TYPES = (
    "USER_MESSAGE",
    "ASSISTANT_MESSAGE",
    "MEMORY_CONFIRMATION_RESOLVED",
    "HUMAN_INPUT_RESOLVED",
    "TOOL_CALL",
    "ASSISTANT_TURN",
    "TOOL_TASK_ACCEPTED",
    "BACKGROUND_RESULT",
    "TOOL_SUBMISSION_FAILED",
)


def _predicate(types: tuple[str, ...]):
    return sa.text(
        "is_deleted = false AND event_type IN ("
        + ", ".join(f"'{event_type}'" for event_type in types)
        + ")"
    )


def _index_exists(bind: sa.engine.Connection, name: str) -> bool:
    return (
        bind.scalar(sa.text("SELECT to_regclass(:name)"), {"name": f'runtime."{name}"'})
        is not None
    )


def _replace_index(types: tuple[str, ...]) -> None:
    """先建临时索引，再切换名称；构建失败时旧索引始终可用。"""
    bind = op.get_bind()
    with op.get_context().autocommit_block():
        # 上一次失败可能留下 __new/__old；若主索引已被改名而临时索引未接上，先恢复主索引。
        if not _index_exists(bind, INDEX) and _index_exists(bind, OLD_INDEX):
            op.execute(f'ALTER INDEX runtime."{OLD_INDEX}" RENAME TO "{INDEX}"')
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS runtime."{TEMP_INDEX}"')
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS runtime."{OLD_INDEX}"')
        op.create_index(
            TEMP_INDEX,
            "canonical_event",
            ["conversation_id", "seq"],
            unique=False,
            schema="runtime",
            postgresql_concurrently=True,
            postgresql_where=_predicate(types),
        )
        if _index_exists(bind, INDEX):
            op.execute(f'ALTER INDEX runtime."{INDEX}" RENAME TO "{OLD_INDEX}"')
        op.execute(f'ALTER INDEX runtime."{TEMP_INDEX}" RENAME TO "{INDEX}"')
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS runtime."{OLD_INDEX}"')


def upgrade() -> None:
    _replace_index(NEW_EVENT_TYPES)


def downgrade() -> None:
    _replace_index(OLD_EVENT_TYPES)
