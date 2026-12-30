"""Local long-running Sync Skill wait foundation on `runtime.tool_operation`.

Explicit physical ownership columns replace hidden JSON/task identity: legacy rows keep
the `TASK` default (metadata-only, no backfill), while LOCAL_SKILL claims carry
owner/epoch/lease and a canonical result-event reference. The partial lease index
serves PG-clock expiry scans. The canonical history index includes tool starts,
cancellations and failed runs for context reconstruction.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
TABLE = "tool_operation"
ACTIVE = "('SUBMIT_PENDING','SUBMITTED','TASK_ACCEPTED','RUNNING','RESULT_RECEIVED','MATERIALIZED')"

INDEX = "ix_canonical_event_history"
TEMP_INDEX = f"{INDEX}__new"
OLD_INDEX = f"{INDEX}__old"
OLD_EVENT_TYPES = (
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
NEW_EVENT_TYPES = (*OLD_EVENT_TYPES, "TOOL_CALL_STARTED", "CANCEL", "RUN_FAILED")


def _history_index_exists(name: str) -> bool:
    return op.get_bind().scalar(
        sa.text("SELECT to_regclass(:name)"), {"name": f"runtime.{name}"}
    ) is not None


def _drop_concurrently(name: str) -> None:
    op.drop_index(
        name, table_name="canonical_event", schema=RUNTIME,
        if_exists=True, postgresql_concurrently=True,
    )


def _replace_history_index(event_types: tuple[str, ...]) -> None:
    with op.get_context().autocommit_block():
        # 恢复旧索引后再清理残留。并发建索引中断时，__new 可能已经存在但无效。
        if not _history_index_exists(INDEX) and _history_index_exists(OLD_INDEX):
            op.execute(f"ALTER INDEX runtime.{OLD_INDEX} RENAME TO {INDEX}")
        _drop_concurrently(TEMP_INDEX)
        _drop_concurrently(OLD_INDEX)
        op.create_index(
            TEMP_INDEX,
            "canonical_event",
            ["conversation_id", "seq"],
            schema=RUNTIME,
            postgresql_concurrently=True,
            postgresql_where=sa.and_(
                sa.column("is_deleted") == sa.false(),
                sa.column("event_type").in_(event_types),
            ),
        )

    # 在同一短事务切换两个名称，提交后再并发删除旧索引。
    if _history_index_exists(INDEX):
        op.execute(f"ALTER INDEX runtime.{INDEX} RENAME TO {OLD_INDEX}")
    op.execute(f"ALTER INDEX runtime.{TEMP_INDEX} RENAME TO {INDEX}")
    with op.get_context().autocommit_block():
        _drop_concurrently(OLD_INDEX)


def _precheck_downgrade(*, history_reverted: bool = False) -> None:
    active = op.get_bind().execute(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM runtime.{TABLE} "
            "WHERE operation_kind = 'LOCAL_SKILL' AND is_deleted = false "
            f"AND status IN {ACTIVE})"
        )
    ).scalar_one()
    if not active:
        return
    blocked = RuntimeError(
        "LOCAL_SKILL_DRAIN_REQUIRED: active LOCAL_SKILL operations must finish before downgrade"
    )
    if history_reverted:
        # 入口的 autocommit_block 先提交只读预检、释放删列锁，再并发恢复 0073 谓词。
        try:
            _replace_history_index(NEW_EVENT_TYPES)
        except Exception as restore_error:
            raise blocked from restore_error
    raise blocked


def upgrade() -> None:
    # 并发建索引会提交前序事务，须先替换索引，再让表变更和版本号一起提交。
    _replace_history_index(NEW_EVENT_TYPES)
    op.add_column(
        TABLE,
        sa.Column(
            "operation_kind",
            sa.Enum("TASK", "LOCAL_SKILL", native_enum=False, create_constraint=False, name="operation_kind"),
            nullable=False,
            server_default=sa.text("'TASK'"),
        ),
        schema=RUNTIME,
    )
    op.create_check_constraint(
        "ck_tool_operation_operation_kind",
        TABLE,
        "operation_kind IN ('TASK','LOCAL_SKILL')",
        schema=RUNTIME,
    )
    op.add_column(
        TABLE, sa.Column("execution_owner", sa.String(128), nullable=True), schema=RUNTIME
    )
    op.add_column(
        TABLE, sa.Column("execution_epoch", sa.BigInteger(), nullable=True), schema=RUNTIME
    )
    op.add_column(
        TABLE,
        sa.Column("execution_lease_until", sa.DateTime(timezone=True), nullable=True),
        schema=RUNTIME,
    )
    op.add_column(TABLE, sa.Column("result_event_id", sa.Uuid(), nullable=True), schema=RUNTIME)
    op.create_check_constraint(
        "ck_tool_operation_execution_lease",
        TABLE,
        "(execution_owner IS NULL AND execution_epoch IS NULL AND execution_lease_until IS NULL) "
        "OR (execution_owner IS NOT NULL AND execution_epoch IS NOT NULL AND execution_epoch >= 1 "
        "AND execution_lease_until IS NOT NULL)",
        schema=RUNTIME,
    )
    op.create_check_constraint(
        "ck_tool_operation_local_skill_owner",
        TABLE,
        "operation_kind <> 'LOCAL_SKILL' OR "
        "(owner_type = 'RUN' AND completion_mode = 'JOIN' AND execution_owner IS NOT NULL)",
        schema=RUNTIME,
    )
    _create_active_lease_index()


def _create_active_lease_index() -> None:
    op.create_index(
        "ix_tool_operation_local_skill_lease",
        TABLE,
        ["execution_lease_until", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "operation_kind = 'LOCAL_SKILL' AND status = 'RUNNING' "
            "AND execution_lease_until IS NOT NULL AND is_deleted = false"
        ),
    )


def downgrade() -> None:
    _precheck_downgrade()
    _replace_history_index(OLD_EVENT_TYPES)
    # 并发建索引跨事务，先取得删列所需的锁，再复核期间是否有新任务进入。
    op.execute("LOCK TABLE runtime.tool_operation IN ACCESS EXCLUSIVE MODE")
    _precheck_downgrade(history_reverted=True)
    op.drop_index("ix_tool_operation_local_skill_lease", table_name=TABLE, schema=RUNTIME)
    op.drop_constraint(
        "ck_tool_operation_local_skill_owner", TABLE, type_="check", schema=RUNTIME
    )
    op.drop_constraint("ck_tool_operation_execution_lease", TABLE, type_="check", schema=RUNTIME)
    op.drop_column(TABLE, "result_event_id", schema=RUNTIME)
    op.drop_column(TABLE, "execution_lease_until", schema=RUNTIME)
    op.drop_column(TABLE, "execution_epoch", schema=RUNTIME)
    op.drop_column(TABLE, "execution_owner", schema=RUNTIME)
    op.drop_constraint("ck_tool_operation_operation_kind", TABLE, type_="check", schema=RUNTIME)
    op.drop_column(TABLE, "operation_kind", schema=RUNTIME)
