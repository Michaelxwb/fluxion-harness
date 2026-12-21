"""Merged runtime PG IO reduction and scheduled hardening schema migration.

按需求发布口径合并原 0070-0073 及定时任务加固 0071/0072：新增 model_call_evidence、
Draft 测试占用列与查询匹配索引；共享 RuntimeSnapshot（去重/repoint/去 run_id）；
running partial index/fillfactor/drop last_checkpoint_id；最后删除旧 PG 模型实时控制三表；
同时加入 task_schedule fire lease 列、坏 revision partial index 与 Draft retention index。
降级不可逆（旧表随直接升级删除，回退走维护窗口备份）。
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.sql.schema import SchemaItem

from migrations.task_lock_order import lock_task_tables

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
CONTROL = "control"
TASK = "task"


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


_CONTENT_COLUMNS = (
    "schema_version",
    "agent_revision",
    "model_revision",
    "agent_json",
    "model_json",
    "skill_catalog_json",
    "mcp_catalog_json",
    "policy_json",
    "prompt_template_version",
)
_REFERENCE_TABLES = ("run_record", "run_continuation", "memory_consolidation_job")


def _canonical(value: object) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _signature(row: sa.RowMapping) -> tuple[object, ...]:
    return tuple(
        row[name]
        if name in ("schema_version", "agent_revision", "model_revision", "prompt_template_version")
        else _canonical(row[name])
        for name in _CONTENT_COLUMNS
    )


def _preflight_groups(bind: sa.Connection) -> list[tuple[dict[str, object], list[object]]]:
    columns = ", ".join(("id", "tenant_id", "content_hash", "create_time", *_CONTENT_COLUMNS))
    rows = bind.execute(
        sa.text(
            f"SELECT {columns} FROM runtime.runtime_snapshot "
            "WHERE is_deleted = false "
            "ORDER BY tenant_id, content_hash, create_time, id"
        )
    ).mappings().all()
    groups: list[tuple[dict[str, object], list[object]]] = []
    active: dict[tuple[str, str], tuple[object, object, list[sa.RowMapping]]] | None = None
    for row in rows:
        key = (str(row["tenant_id"]), str(row["content_hash"]))
        signature = _signature(row)
        if active is not None and active[0] == key:
            if active[1] != signature:
                mismatched = [
                    name
                    for name, left, right in zip(_CONTENT_COLUMNS, active[1], signature, strict=True)
                    if left != right
                ]
                raise RuntimeError(
                    "runtime_snapshot preflight conflict: "
                    f"tenant_id={key[0]} content_hash={key[1]} "
                    f"columns={','.join(mismatched)} rows={active[2][0]['id']},{row['id']}"
                )
            active[2].append(row)
        else:
            active = (key, signature, [row])
            groups.append(({"tenant_id": key[0], "content_hash": key[1]}, active[2]))
    return groups


def _deduplicate(bind: sa.Connection) -> None:
    groups = _preflight_groups(bind)
    duplicate_map: list[dict[str, object]] = []
    for _key, rows in groups:
        canonical = rows[0]
        for duplicate in rows[1:]:
            duplicate_map.append(
                {"duplicate_id": duplicate["id"], "canonical_id": canonical["id"]}
            )
    bind.execute(
        sa.text(
            "CREATE TEMP TABLE runtime_snapshot_merge_map ("
            "duplicate_id uuid PRIMARY KEY, canonical_id uuid NOT NULL) ON COMMIT DROP"
        )
    )
    for start in range(0, len(duplicate_map), 500):
        bind.execute(
            sa.text(
                "INSERT INTO runtime_snapshot_merge_map (duplicate_id, canonical_id) "
                "VALUES (:duplicate_id, :canonical_id)"
            ),
            duplicate_map[start : start + 500],
        )
    for table in _REFERENCE_TABLES:
        expected = int(
            bind.execute(
                sa.text(
                    f"SELECT count(*) FROM runtime.{table} t "
                    "JOIN runtime_snapshot_merge_map m ON t.snapshot_id = m.duplicate_id"
                )
            ).scalar_one()
        )
        result = bind.execute(
            sa.text(
                f"UPDATE runtime.{table} t SET snapshot_id = m.canonical_id "
                "FROM runtime_snapshot_merge_map m WHERE t.snapshot_id = m.duplicate_id"
            )
        )
        if int(result.rowcount or 0) != expected:
            raise RuntimeError(
                f"runtime_snapshot repoint count mismatch: table={table} "
                f"expected={expected} updated={result.rowcount}"
            )
        remaining = int(
            bind.execute(
                sa.text(
                    f"SELECT count(*) FROM runtime.{table} t "
                    "JOIN runtime_snapshot_merge_map m ON t.snapshot_id = m.duplicate_id"
                )
            ).scalar_one()
        )
        if remaining:
            raise RuntimeError(
                f"runtime_snapshot repoint incomplete: table={table} remaining={remaining}"
            )
    deleted = bind.execute(
        sa.text(
            "DELETE FROM runtime.runtime_snapshot s USING runtime_snapshot_merge_map m "
            "WHERE s.id = m.duplicate_id"
        )
    )
    if int(deleted.rowcount or 0) != len(duplicate_map):
        raise RuntimeError(
            "runtime_snapshot duplicate delete mismatch: "
            f"expected={len(duplicate_map)} deleted={deleted.rowcount}"
        )


def _share_snapshots() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "LOCK TABLE runtime.runtime_snapshot, runtime.run_record, "
            "runtime.run_continuation, runtime.memory_consolidation_job "
            "IN ACCESS EXCLUSIVE MODE"
        )
    )
    _deduplicate(bind)
    op.drop_constraint(
        "uq_runtime_snapshot_run_id", "runtime_snapshot", type_="unique", schema=RUNTIME
    )
    op.drop_index("ix_runtime_snapshot_content_hash", table_name="runtime_snapshot", schema=RUNTIME)
    op.drop_column("runtime_snapshot", "run_id", schema=RUNTIME)
    op.create_index(
        "uq_runtime_snapshot_tenant_content_hash",
        "runtime_snapshot",
        ["tenant_id", "content_hash"],
        unique=True,
        schema=RUNTIME,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index("ix_run_record_snapshot_id", "run_record", ["snapshot_id"], schema=RUNTIME)
    op.create_index(
        "ix_run_continuation_snapshot_id", "run_continuation", ["snapshot_id"], schema=RUNTIME
    )
    op.create_index(
        "ix_memory_job_snapshot_id", "memory_consolidation_job", ["snapshot_id"], schema=RUNTIME
    )


def _hot_schema() -> None:
    op.execute("ALTER TABLE runtime.run_record SET (fillfactor = 80)")
    op.execute("ALTER TABLE task.task_execution SET (fillfactor = 80)")
    op.drop_index(
        "ix_run_record_running_lease_until", table_name="run_record", schema=RUNTIME
    )
    op.create_index(
        "ix_run_record_running",
        "run_record",
        ["id"],
        schema=RUNTIME,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.drop_index(
        "ix_task_execution_running_lease_until", table_name="task_execution", schema=TASK
    )
    op.create_index(
        "ix_task_execution_running",
        "task_execution",
        ["id"],
        schema=TASK,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.drop_column("task_execution", "last_checkpoint_id", schema=TASK)


def _drop_legacy_model_control() -> None:
    for table in ("model_call_lease", "model_dispatch_state", "model_capacity"):
        op.drop_table(table, schema=RUNTIME)


def _scheduled_task_hardening() -> None:
    """Former 0071/0072: fire claim lease columns and bounded scheduler indexes."""
    op.add_column(
        "task_schedule",
        sa.Column("fire_lease_owner", sa.String(length=128), nullable=True),
        schema=TASK,
    )
    op.add_column(
        "task_schedule",
        sa.Column("fire_lease_until", sa.DateTime(timezone=True), nullable=True),
        schema=TASK,
    )
    op.create_index(
        "ix_task_schedule_invalid",
        "task_schedule",
        ["next_fire_at", "tenant_id"],
        schema=TASK,
        postgresql_where=sa.text(
            "status = 'ACTIVE' AND is_deleted = false AND current_revision_id IS NULL"
        ),
    )
    op.create_index(
        "ix_task_schedule_draft_retention",
        "task_schedule_draft",
        ["tenant_id", "status", "expires_at"],
        schema=TASK,
        postgresql_where=sa.text(
            "is_deleted = false AND status IN ('PENDING', 'EXPIRED', 'CANCELLED', 'REJECTED')"
        ),
    )


def upgrade() -> None:
    lock_task_tables()
    _create_evidence()
    _add_draft_columns()
    _create_query_indexes()
    _share_snapshots()
    _hot_schema()
    _drop_legacy_model_control()
    _scheduled_task_hardening()


def downgrade() -> None:
    raise RuntimeError(
        "LEGACY_MODEL_CONTROL_DROP_IS_IRREVERSIBLE: 旧实时容量/调度/租约表随直接升级删除，"
        "回退请恢复维护窗口备份并同时回退 Redis 控制面版本"
    )
