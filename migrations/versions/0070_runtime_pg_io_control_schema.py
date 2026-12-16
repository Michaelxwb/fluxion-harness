"""TASK-003: model call evidence, draft occupancy fields and additive query indexes.

直接升级的增量 schema 基础：只新增 `runtime.model_call_evidence`、Draft 测试占用列、
artifact 输出登记唯一表达式索引与 §3.5 查询匹配索引；不删除旧模型三表/旧 ORM/旧列，
不替换 run/task running lease 索引或改 fillfactor（分别在 TASK-007/TASK-015）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.sql.schema import SchemaItem

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
CONTROL = "control"


def _standard() -> list[SchemaItem]:
    return [
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "create_time", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "update_time", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column("tenant_id", sa.String(64), nullable=False),
    ]


def _create_evidence() -> None:
    op.create_table(
        "model_call_evidence",
        *_standard(),
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("owner_type", sa.String(16), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("task_actor_user_id", sa.Uuid()),
        sa.Column("model_id", sa.Uuid(), nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("credential_revision", sa.BigInteger(), nullable=False),
        sa.Column("key_resource_id", sa.Uuid(), nullable=False),
        sa.Column("quota_group_id", sa.Uuid()),
        sa.Column("workload", sa.String(16), nullable=False),
        sa.Column("lease_owner", sa.String(128), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'ACTIVE'")),
        sa.Column("outcome", sa.String(24)),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("retention_until", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "owner_type IN ('RUN','MEMORY_JOB','PROBE','TASK')",
            name="ck_model_call_evidence_owner_type",
        ),
        sa.CheckConstraint(
            "(owner_type = 'TASK') = (task_actor_user_id IS NOT NULL)",
            name="ck_model_call_evidence_task_actor",
        ),
        sa.CheckConstraint(
            "workload IN ('INTERACTIVE','BACKGROUND','PROBE')",
            name="ck_model_call_evidence_workload",
        ),
        sa.CheckConstraint(
            "state IN ('ACTIVE','UNKNOWN','SETTLED')", name="ck_model_call_evidence_state"
        ),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('NOT_SENT','SUCCEEDED','FAILED','ADMIN_SETTLED')",
            name="ck_model_call_evidence_outcome",
        ),
        sa.CheckConstraint(
            "credential_revision >= 1", name="ck_model_call_evidence_credential_revision"
        ),
        sa.CheckConstraint("epoch >= 1", name="ck_model_call_evidence_epoch"),
        sa.CheckConstraint("reserved_tokens >= 0", name="ck_model_call_evidence_reserved_tokens"),
        sa.CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) AND "
            "(output_tokens IS NULL OR output_tokens >= 0)",
            name="ck_model_call_evidence_usage",
        ),
        sa.CheckConstraint(
            "state <> 'SETTLED' OR "
            "(settled_at IS NOT NULL AND retention_until IS NOT NULL AND outcome IS NOT NULL)",
            name="ck_model_call_evidence_settled_fields",
        ),
        sa.CheckConstraint("is_deleted = false", name="ck_model_call_evidence_not_deleted"),
        schema=RUNTIME,
    )
    op.create_index(
        "ix_model_call_evidence_open",
        "model_call_evidence",
        ["tenant_id", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text("state IN ('ACTIVE','UNKNOWN')"),
    )
    op.create_index(
        "ix_model_call_evidence_settled_retention",
        "model_call_evidence",
        ["tenant_id", "retention_until", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text("state = 'SETTLED'"),
    )


def _add_draft_columns() -> None:
    op.add_column(
        "skill_draft", sa.Column("test_lease_owner_token", sa.String(128)), schema=CONTROL
    )
    op.add_column("skill_draft", sa.Column("test_execution_id", sa.Uuid()), schema=CONTROL)
    op.add_column("skill_draft", sa.Column("test_run_id", sa.Uuid()), schema=CONTROL)
    op.add_column(
        "skill_draft", sa.Column("test_lease_until", sa.DateTime(timezone=True)), schema=CONTROL
    )


def _create_query_indexes() -> None:
    op.create_index(
        "ix_channel_upload_expiry",
        "channel_upload",
        ["tenant_id", "expires_at", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index(
        "ix_channel_notification_retention",
        "channel_notification",
        ["tenant_id", "create_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "delivery_state IN ('DELIVERED','NOT_REQUIRED') AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_channel_notification_conversation",
        "channel_notification",
        ["tenant_id", "user_id", "conversation_id", "seq"],
        schema=RUNTIME,
        postgresql_include=["read_at"],
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index(
        "ix_run_record_claimable",
        "run_record",
        ["status", "update_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "status IN ('CREATED','WAITING_TOOL') AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_canonical_event_summary",
        "canonical_event",
        ["tenant_id", "conversation_id", sa.text("seq DESC")],
        schema=RUNTIME,
        postgresql_where=sa.text("event_type = 'CONTEXT_SUMMARY' AND is_deleted = false"),
    )
    op.create_index(
        "ix_canonical_event_memory_resume",
        "canonical_event",
        ["tenant_id", "conversation_id", sa.text("seq DESC")],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "event_type = 'MEMORY_RESUME_OPTIONS' AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_canonical_event_artifacts",
        "canonical_event",
        ["tenant_id", "conversation_id", sa.text("seq DESC")],
        schema=RUNTIME,
        postgresql_where=sa.text("event_type = 'ARTIFACT_CREATED' AND is_deleted = false"),
    )
    op.create_index(
        "ix_canonical_event_stream_retention",
        "canonical_event",
        ["tenant_id", "create_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "stream_type IS NOT NULL AND event_type <> 'ARTIFACT_CREATED' "
            "AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_canonical_event_visible_retention",
        "canonical_event",
        ["tenant_id", "create_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "event_type IN ('USER_MESSAGE','ASSISTANT_MESSAGE') "
            "AND stream_type IS NULL AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_canonical_event_user_message_recency",
        "canonical_event",
        ["tenant_id", "conversation_id", sa.text("create_time DESC")],
        schema=RUNTIME,
        postgresql_where=sa.text("event_type = 'USER_MESSAGE' AND is_deleted = false"),
    )
    op.create_index(
        "ix_tool_result_inbox_late_unmaterialized",
        "tool_result_inbox",
        ["create_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "late = true AND materialized = false AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_memory_job_claim_global",
        "memory_consolidation_job",
        ["next_attempt_at", "create_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "status IN ('PENDING','RETRY') AND is_deleted = false"
        ),
    )
    op.create_index(
        "ix_memory_job_lease_global",
        "memory_consolidation_job",
        ["lease_until", "create_time", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text("status = 'RUNNING' AND is_deleted = false"),
    )
    op.create_index(
        "ix_user_memory_expiry_global",
        "user_memory",
        ["expires_at", "tenant_id", "user_id"],
        schema=RUNTIME,
        postgresql_where=sa.text("expires_at IS NOT NULL AND is_deleted = false"),
    )
    op.create_index(
        "ix_run_interrupt_confirm_expiry_global",
        "run_interrupt",
        ["expires_at", "id"],
        schema=RUNTIME,
        postgresql_where=sa.text(
            "interrupt_type = 'MEMORY_CONFIRMATION' AND status = 'WAITING' "
            "AND is_deleted = false"
        ),
    )
    op.create_index(
        "uq_artifact_output_registration",
        "artifact",
        ["tenant_id", "run_id", "checksum", sa.text("(metadata_json ->> 'relative_path')")],
        unique=True,
        schema=RUNTIME,
        postgresql_where=sa.text("is_deleted = false AND artifact_type = 'OUTPUT'"),
    )


def upgrade() -> None:
    _create_evidence()
    _add_draft_columns()
    _create_query_indexes()


def downgrade() -> None:
    for table, name in (
        ("artifact", "uq_artifact_output_registration"),
        ("run_interrupt", "ix_run_interrupt_confirm_expiry_global"),
        ("user_memory", "ix_user_memory_expiry_global"),
        ("memory_consolidation_job", "ix_memory_job_lease_global"),
        ("memory_consolidation_job", "ix_memory_job_claim_global"),
        ("tool_result_inbox", "ix_tool_result_inbox_late_unmaterialized"),
        ("canonical_event", "ix_canonical_event_user_message_recency"),
        ("canonical_event", "ix_canonical_event_visible_retention"),
        ("canonical_event", "ix_canonical_event_stream_retention"),
        ("canonical_event", "ix_canonical_event_artifacts"),
        ("canonical_event", "ix_canonical_event_memory_resume"),
        ("canonical_event", "ix_canonical_event_summary"),
        ("run_record", "ix_run_record_claimable"),
        ("channel_notification", "ix_channel_notification_conversation"),
        ("channel_notification", "ix_channel_notification_retention"),
        ("channel_upload", "ix_channel_upload_expiry"),
    ):
        op.drop_index(name, table_name=table, schema=RUNTIME)
    op.drop_column("skill_draft", "test_lease_until", schema=CONTROL)
    op.drop_column("skill_draft", "test_run_id", schema=CONTROL)
    op.drop_column("skill_draft", "test_execution_id", schema=CONTROL)
    op.drop_column("skill_draft", "test_lease_owner_token", schema=CONTROL)
    op.drop_table("model_call_evidence", schema=RUNTIME)
