"""Local long-running Sync Skill wait foundation on `runtime.tool_operation`.

Explicit physical ownership columns replace hidden JSON/task identity: legacy rows keep
the `TASK` default (metadata-only, no backfill), while LOCAL_SKILL claims carry
owner/epoch/lease and a canonical result-event reference. The partial lease index
serves PG-clock expiry scans.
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


def _precheck_downgrade() -> None:
    active = op.get_bind().execute(
        sa.text(
            f"SELECT count(*) FROM runtime.{TABLE} "
            "WHERE operation_kind = 'LOCAL_SKILL' AND is_deleted = false "
            f"AND status IN {ACTIVE}"
        )
    ).scalar_one()
    if active:
        raise RuntimeError(
            "LOCAL_SKILL_DRAIN_REQUIRED: active LOCAL_SKILL operations must finish before downgrade"
        )


def upgrade() -> None:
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
