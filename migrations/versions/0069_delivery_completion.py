"""Delivery completion: immediate route freeze, outbox preparation and cancelled states.

`task.message_outbox` gains PREPARING/CANCELLED/UNKNOWN plus a separate prepare budget;
`task_execution.immediate_route_id` freezes the creation-time external target. The backfill
only accepts an unambiguous original PUSH route and leaves ambiguous/no-route executions NULL;
the new app treats NULL as NONE and never guesses a recipient.

`task.task_delivery.superseded_at` makes cutover handover explicit so read models never infer
it from another target row. The downgrade narrows only the newly added column/index/constraints;
it intentionally keeps the widened status/kind CHECKs: rolling them back could delete or relabel
already-persisted facts (same rule as migration 0065).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from migrations.task_lock_order import lock_task_tables

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None

TASK = "task"
RUNTIME = "runtime"
OUTBOX = "message_outbox"


def _backfill_immediate_route() -> None:
    op.execute(
        """
        UPDATE task.task_execution AS execution
        SET immediate_route_id = candidate.route_id
        FROM (
            SELECT tenant_id, execution_id,
                   min(delivery_route_id::text)::uuid AS route_id
            FROM task.task_delivery
            WHERE delivery_kind = 'PUSH' AND is_deleted = false
            GROUP BY tenant_id, execution_id
            HAVING count(DISTINCT delivery_route_id) = 1
        ) AS candidate
        WHERE execution.tenant_id = candidate.tenant_id
          AND execution.id = candidate.execution_id
          AND execution.schedule_revision_id IS NULL
          AND execution.immediate_route_id IS NULL
        """
    )


def upgrade() -> None:
    lock_task_tables()
    op.add_column(
        "task_execution",
        sa.Column("immediate_route_id", sa.Uuid(), nullable=True),
        schema=TASK,
    )
    op.create_foreign_key(
        "fk_task_execution_immediate_route",
        "task_execution",
        "delivery_route",
        ["immediate_route_id"],
        ["id"],
        source_schema=TASK,
        referent_schema=TASK,
        ondelete="SET NULL",
    )
    _backfill_immediate_route()

    op.add_column(
        OUTBOX,
        sa.Column("prepare_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        schema=TASK,
    )
    op.drop_constraint("status", OUTBOX, schema=TASK, type_="check")
    op.create_check_constraint(
        "status",
        OUTBOX,
        "status IN ('PREPARING','PENDING','APPLIED','FAILED','CANCELLED','UNKNOWN')",
        schema=TASK,
    )
    op.create_check_constraint(
        "kind", OUTBOX, "kind IN ('TASK_RESULT','HUMAN_QUESTION')", schema=TASK
    )
    op.create_check_constraint("prepare_attempts", OUTBOX, "prepare_attempts >= 0", schema=TASK)
    op.drop_index("ix_task_message_outbox_due", table_name=OUTBOX, schema=TASK)
    op.create_index(
        "ix_task_message_outbox_due",
        OUTBOX,
        ["tenant_id", "next_attempt_at"],
        schema=TASK,
        postgresql_where=sa.text("status IN ('PREPARING','PENDING')"),
    )

    op.add_column(
        "task_delivery",
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        schema=TASK,
    )

    op.drop_constraint("status", "message_delivery", schema=RUNTIME, type_="check")
    op.create_check_constraint(
        "status",
        "message_delivery",
        "status IN ('PENDING','DELIVERING','DELIVERED','DEGRADED','UNKNOWN','FAILED','CANCELLED')",
        schema=RUNTIME,
    )
    op.drop_constraint("status", "message_delivery_attempt", schema=RUNTIME, type_="check")
    op.create_check_constraint(
        "status",
        "message_delivery_attempt",
        "status IN ('PENDING','DELIVERING','DELIVERED','DEGRADED','UNKNOWN','FAILED','CANCELLED')",
        schema=RUNTIME,
    )


def downgrade() -> None:
    # Do not narrow status/kind CHECKs: already-persisted PREPARING/CANCELLED/UNKNOWN
    # facts must survive a pre-open rollback unchanged.
    op.drop_index("ix_task_message_outbox_due", table_name=OUTBOX, schema=TASK)
    op.create_index(
        "ix_task_message_outbox_due",
        OUTBOX,
        ["tenant_id", "next_attempt_at"],
        schema=TASK,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.drop_column("task_delivery", "superseded_at", schema=TASK)
    op.drop_constraint("prepare_attempts", OUTBOX, schema=TASK, type_="check")
    op.drop_constraint("kind", OUTBOX, schema=TASK, type_="check")
    op.drop_column(OUTBOX, "prepare_attempts", schema=TASK)

    op.drop_constraint(
        "fk_task_execution_immediate_route", "task_execution", schema=TASK, type_="foreignkey"
    )
    op.drop_column("task_execution", "immediate_route_id", schema=TASK)
