"""TASK-017 (FEAT-15 foundation): LOCAL_SKILL ownership fencing and result facts.

真实边界：真实 PostgreSQL 行、唯一/检查约束、canonical_event 与迁移升级/回滚；不 mock
数据库时钟或约束。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.async_tools.local_skill_wait import (
    LocalSkillFenceRejected,
    LocalSkillOwner,
    claim_local_skill_operation,
    commit_local_skill_result,
    local_skill_result_payload,
    persist_local_skill_trust,
    verify_local_skill_owner,
)
from muad_agent_runtime.application.audit_batcher import AuditWriteError
from muad_agent_runtime.application.task_family import skill_family
from muad_agent_runtime.infrastructure.db import SessionFactory, get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import ToolOperation
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    ToolCallAudit,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    OperationKind,
    OperationStatus,
    RunStatus,
    ToolCompletedEvent,
    ToolEventArtifact,
    ToolEventOutcome,
    canonical_json,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from agent_runtime.conftest import TenantContext
from agent_runtime.test_capacity_webchat_clock_lease import _wait_for_lock_waiter
from agent_runtime.test_clock_and_checkpoint_folding import _capture_sql

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
INPUT_HASH = "sha256:" + "a" * 64


def _completed(
    call_id: str,
    *,
    content: str = '{"ok": true, "value": 1}',
    artifacts: tuple[ToolEventArtifact, ...] = (),
) -> ToolCompletedEvent:
    return ToolCompletedEvent(
        tool_call_id=call_id,
        tool_name="execute",
        status="OK",
        outcome=ToolEventOutcome(business_status="SUCCEEDED", failure_layer="NONE"),
        content=content,
        artifacts=list(artifacts),
    )


async def _seed_run(
    tenant: TenantContext,
    *,
    owner: str = "owner-a",
    epoch: int = 3,
    status: RunStatus = RunStatus.RUNNING,
    cancel_requested: bool = False,
    lease_seconds: int = 60,
    deadline_seconds: int = 600,
    start: datetime | None = None,
) -> RunRecord:
    now = start or datetime.now(UTC)
    running = status is RunStatus.RUNNING
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=uuid.uuid4(),
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="local-skill-probe",
            trace_id=uuid.uuid4().hex,
            start_time=now,
            deadline_at=now + timedelta(seconds=deadline_seconds),
            cancel_requested=cancel_requested,
            lease_owner=owner if running else None,
            execution_epoch=epoch,
            lease_until=now + timedelta(seconds=lease_seconds) if running else None,
        )
        session.add(run)
        await session.commit()
        return run


async def _claim(
    run: RunRecord,
    *,
    factory: SessionFactory | None = None,
    call_id: str = "call-1",
    input_hash: str = INPUT_HASH,
    now: datetime | None = None,
    lease_sec: float = 60.0,
) -> ToolOperation:
    return await claim_local_skill_operation(
        factory or get_session_factory(),
        ExecutionIdentity.of(run),
        actor_user_id=run.user_id,
        source_tool_call_id=call_id,
        input_hash=input_hash,
        submission_json={"tool_call_id": call_id, "skill": {"key": "demo"}},
        lease_sec=lease_sec,
        now=now,
    )


def _owner(operation: ToolOperation) -> LocalSkillOwner:
    assert operation.execution_owner is not None and operation.execution_epoch is not None
    return LocalSkillOwner(
        operation.tenant_id,
        operation.id,
        operation.execution_owner,
        operation.execution_epoch,
    )


async def _set_run_state(
    run_id: uuid.UUID,
    *,
    status: RunStatus,
    lease_owner: str | None = None,
    lease_until: datetime | None = None,
    cancel_requested: bool | None = None,
    deadline_at: datetime | None = None,
) -> None:
    async with get_session_factory()() as session, session.begin():
        values: dict[str, Any] = {
            "status": status,
            "lease_owner": lease_owner,
            "lease_until": lease_until,
            "update_time": datetime.now(UTC),
        }
        if cancel_requested is not None:
            values["cancel_requested"] = cancel_requested
        if deadline_at is not None:
            values["deadline_at"] = deadline_at
        await session.execute(
            sa.update(RunRecord).where(RunRecord.id == run_id).values(**values)
        )


async def _waiting(run: RunRecord) -> None:
    await _set_run_state(run.id, status=RunStatus.WAITING_TOOL)


async def test_local_submission_stores_execution_identity_once_and_preserves_inputs(
    tenant: TenantContext,
) -> None:
    run = await _seed_run(tenant)
    identity = {"execution_id": "exec-1", "workspace_relative_dir": "outputs/exec-1"}
    frozen = {
        "tool_name": "execute", "skill_key": "weather",
        "skill": {"skill_id": "s", "artifact_id": "a", "version": "v1", "checksum": "hash"},
        "input": {"region": "north"}, "argv": ["report"], "timeout_sec": 30,
        "source_run_epoch": run.execution_epoch, "audit": {"prepared_args_hash": INPUT_HASH},
        "trust": {**identity, "registerable": None, "outputs": []},
    }
    audit = {"tool_name": "execute", "tool_kind": "SKILL", "prepared_args_hash": INPUT_HASH}
    submission = {**frozen, **identity, "tool_call_id": "call-1", "audit": dict(audit)}
    operation = await claim_local_skill_operation(
        get_session_factory(), ExecutionIdentity.of(run), actor_user_id=run.user_id,
        source_tool_call_id="call-1", input_hash=INPUT_HASH, submission_json=submission, lease_sec=60,
    )
    stored = await _fetch_operation(operation.id)
    assert stored.submission_json == frozen
    assert stored.source_tool_call_id == "call-1" and stored.input_hash == INPUT_HASH
    assert submission == {**frozen, **identity, "tool_call_id": "call-1", "audit": audit}
    assert stored.task_snapshot_hash == "sha256:" + sha256(canonical_json(frozen).encode()).hexdigest()
    async with get_session_factory()() as session:
        compact, original = (await session.execute(
            sa.select(
                sa.func.pg_column_size(ToolOperation.submission_json),
                sa.func.pg_column_size(sa.literal(submission, type_=JSONB)),
            ).where(ToolOperation.tenant_id == tenant.tenant_id, ToolOperation.id == operation.id)
        )).one()
    assert compact < original


async def test_local_submission_rejects_conflicts_and_uses_frozen_audit(tenant: TenantContext) -> None:
    run = await _seed_run(tenant)
    audit = {"tool_name": "execute", "tool_kind": "SKILL", "started_at": datetime.now(UTC).isoformat()}

    async def claim(call_id: str) -> ToolOperation:
        return await claim_local_skill_operation(
            get_session_factory(), ExecutionIdentity.of(run), actor_user_id=run.user_id,
            source_tool_call_id="call-1", input_hash=INPUT_HASH, lease_sec=60,
            submission_json={"tool_call_id": call_id, "tool_name": "execute", "audit": audit},
        )

    operation = await claim("call-1")
    with pytest.raises(AppError) as conflict:
        await claim("other")
    assert conflict.value.code == ErrorCode.TOOL_RESULT_BINDING_MISMATCH
    await _waiting(run)
    completed = _completed("call-1")
    with pytest.raises(AppError) as wrong_name:
        await commit_local_skill_result(
            get_session_factory(), _owner(operation), completed.model_copy(update={"tool_name": "other"}),
        )
    assert wrong_name.value.code == ErrorCode.TOOL_RESULT_BINDING_MISMATCH
    await commit_local_skill_result(get_session_factory(), _owner(operation), completed)
    async with get_session_factory()() as session:
        stored = await session.scalar(sa.select(ToolCallAudit).where(
            ToolCallAudit.tenant_id == run.tenant_id, ToolCallAudit.run_id == run.id,
        ))
        assert stored is not None and stored.tool_name == "execute" and stored.tool_kind == "SKILL"


@pytest.mark.parametrize("winner", ["second", "s" * 128])
async def test_second_completed_skill_preserves_first_family_without_run_update(
    tenant: TenantContext, winner: str,
) -> None:
    run = await _seed_run(tenant)

    async def claim(key: str) -> LocalSkillOwner:
        operation = await claim_local_skill_operation(
            get_session_factory(), ExecutionIdentity.of(run), actor_user_id=run.user_id,
            source_tool_call_id=key, input_hash=INPUT_HASH, lease_sec=60,
            submission_json={"tool_name": "execute", "skill_key": key},
        )
        return _owner(operation)

    first, second = await claim("first"), await claim(winner)
    await _waiting(run)
    with _capture_sql(get_engine()) as statements:
        await commit_local_skill_result(get_session_factory(), second, _completed(winner))
        await commit_local_skill_result(get_session_factory(), first, _completed("first"))
    assert len([sql for sql in statements if "UPDATE runtime.run_record SET task_family" in sql]) == 1
    async with get_session_factory()() as session:
        family = await session.scalar(sa.select(RunRecord.task_family).where(
            RunRecord.tenant_id == run.tenant_id, RunRecord.id == run.id,
        ))
    assert family == skill_family(winner)


async def test_repeated_trust_checks_fence_without_rewriting_operation(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    operation = await _claim(run, now=now)
    await _waiting(run)
    factory, owner = get_session_factory(), _owner(operation)
    trust = {
        "execution_id": "exec-1", "workspace_relative_dir": "outputs/exec-1",
        "registerable": True, "outputs": [{"relative_path": "result.txt", "size": 1}],
    }
    await persist_local_skill_trust(factory, owner, trust, now=now)
    later = now + timedelta(seconds=1)
    with _capture_sql(get_engine()) as statements:
        await persist_local_skill_trust(factory, owner, dict(reversed(trust.items())), now=later)
    assert any("FROM runtime.tool_operation" in sql and "FOR UPDATE" in sql for sql in statements)
    assert not any("UPDATE runtime.tool_operation" in sql for sql in statements)
    assert (await _fetch_operation(operation.id)).update_time == now
    with pytest.raises(LocalSkillFenceRejected):
        await persist_local_skill_trust(factory, replace(owner, epoch=owner.epoch + 1), trust, now=later)
    with pytest.raises(AppError) as mismatch:
        await persist_local_skill_trust(factory, owner, {**trust, "execution_id": "other"}, now=later)
    assert mismatch.value.code == ErrorCode.TOOL_RESULT_BINDING_MISMATCH
    with _capture_sql(get_engine()) as statements:
        await commit_local_skill_result(factory, owner, _completed("call-1"), trust_facts=trust, now=later)
    updates = [sql for sql in statements if "UPDATE runtime.tool_operation" in sql]
    assert len(updates) == 1 and "submission_json" not in updates[0]
    stored = await _fetch_operation(operation.id)
    assert stored.submission_json["trust"] == trust and stored.result_event_id is not None


async def test_trust_changes_preserve_json_types_and_final_registration(tenant: TenantContext) -> None:
    run = await _seed_run(tenant)
    operation = await _claim(run)
    await _waiting(run)
    factory, owner = get_session_factory(), _owner(operation)
    initial = {"execution_id": "exec-1", "workspace_relative_dir": "outputs/exec-1", "registerable": 1}
    await persist_local_skill_trust(factory, owner, initial)
    verified = {**initial, "registerable": True}
    await persist_local_skill_trust(factory, owner, verified)
    stored = (await _fetch_operation(operation.id)).submission_json["trust"]
    assert isinstance(stored, dict) and stored["registerable"] is True
    final = {**verified, "outputs": [{"relative_path": "result.txt", "artifact_id": str(uuid.uuid4())}]}
    with _capture_sql(get_engine()) as statements:
        await commit_local_skill_result(factory, owner, _completed("call-1"), trust_facts=final)
    updates = [sql for sql in statements if "UPDATE runtime.tool_operation" in sql]
    assert len(updates) == 1 and "submission_json" in updates[0] and "result_event_id" in updates[0]
    assert (await _fetch_operation(operation.id)).submission_json["trust"] == final


async def _event_count(tenant_id: str, event_type: str = "TOOL_CALL") -> int:
    async with get_session_factory()() as session:
        return int(
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(CanonicalEvent)
                .where(
                    CanonicalEvent.tenant_id == tenant_id,
                    CanonicalEvent.event_type == event_type,
                )
            )
            or 0
        )


async def _fetch_operation(operation_id: uuid.UUID) -> ToolOperation:
    async with get_session_factory()() as session:
        row = await session.get(ToolOperation, operation_id)
        assert row is not None
        return row


async def _assert_stale_commit_rejected(
    tenant: TenantContext,
    now: datetime,
    *,
    call_id: str,
    mutate: str,
) -> None:
    run = await _seed_run(tenant, start=now)
    operation = await _claim(run, call_id=call_id, now=now)
    owner = _owner(operation)
    await _waiting(run)
    if mutate == "cancel_operation":
        async with get_session_factory()() as session, session.begin():
            await session.execute(
                sa.update(ToolOperation)
                .where(ToolOperation.id == operation.id)
                .values(cancel_requested=True)
            )
    elif mutate == "cancel_run":
        await _set_run_state(run.id, status=RunStatus.WAITING_TOOL, cancel_requested=True)
    elif mutate == "terminal_run":
        await _set_run_state(run.id, status=RunStatus.FAILED)
    elif mutate == "deadline":
        await _set_run_state(
            run.id,
            status=RunStatus.WAITING_TOOL,
            deadline_at=now - timedelta(seconds=1),
        )
    elif mutate == "running":
        await _set_run_state(
            run.id,
            status=RunStatus.RUNNING,
            lease_owner=run.lease_owner,
            lease_until=now + timedelta(seconds=30),
        )
    if mutate == "owner":
        owner = LocalSkillOwner(owner.tenant_id, owner.operation_id, "other-owner", owner.epoch)
    elif mutate == "epoch":
        owner = LocalSkillOwner(owner.tenant_id, owner.operation_id, owner.owner, owner.epoch + 1)
    commit_now = now + timedelta(seconds=120) if mutate == "lease" else now + timedelta(seconds=1)
    with pytest.raises(LocalSkillFenceRejected):
        await commit_local_skill_result(
            get_session_factory(),
            owner,
            _completed(call_id),
            now=commit_now,
        )
    row = await _fetch_operation(operation.id)
    assert row.status is OperationStatus.RUNNING
    assert row.result_event_id is None
    assert await _event_count(tenant.tenant_id) == 0


def test_operation_kind_contract_and_model_columns() -> None:
    assert {item.value for item in OperationKind} == {"TASK", "LOCAL_SKILL"}
    table = ToolOperation.__table__
    new_columns = {
        "operation_kind",
        "execution_owner",
        "execution_epoch",
        "execution_lease_until",
        "result_event_id",
    }
    assert new_columns <= set(table.columns.keys())
    assert table.c.operation_kind.nullable is False
    assert table.c.execution_owner.nullable is True
    assert table.c.execution_epoch.nullable is True
    assert table.c.execution_lease_until.nullable is True
    assert table.c.result_event_id.nullable is True
    assert isinstance(table.c.execution_lease_until.type, sa.DateTime)
    assert table.c.execution_lease_until.type.timezone is True
    checks = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert {
        "ck_tool_operation_operation_kind",
        "ck_tool_operation_execution_lease",
        "ck_tool_operation_local_skill_owner",
    } <= checks
    indexes = {index.name: index for index in table.indexes}
    lease_index = indexes["ix_tool_operation_local_skill_lease"]
    assert [column.name for column in lease_index.columns] == [
        "execution_lease_until",
        "id",
    ]
    assert "is_deleted = false" in str(lease_index.dialect_options["postgresql"]["where"])


def _migration(info: dict[str, str], tmp_path: Path, direction: str, target: str):
    ini = tmp_path / "local-skill-foundation.ini"
    ini.write_text(
        "[alembic]\nscript_location = migrations\nprepend_sys_path = .\n"
        f"sqlalchemy.url = {info['database_url']}\n",
        encoding="utf-8",
    )
    return subprocess.run(
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), direction, target],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )


async def _migrate(info: dict[str, str], tmp_path: Path, direction: str, target: str):
    return await asyncio.to_thread(_migration, info, tmp_path, direction, target)


async def _assert_schema_parity(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        columns = await connection.run_sync(
            lambda sync: sa.inspect(sync).get_columns("tool_operation", schema="runtime")
        )
        checks = await connection.run_sync(
            lambda sync: sa.inspect(sync).get_check_constraints(
                "tool_operation", schema="runtime"
            )
        )
        indexes = await connection.run_sync(
            lambda sync: sa.inspect(sync).get_indexes("tool_operation", schema="runtime")
        )
    table = ToolOperation.__table__
    db_columns = {item["name"]: item for item in columns}
    assert set(db_columns) == set(table.columns.keys())
    for column in table.columns:
        assert db_columns[column.name]["nullable"] == column.nullable
    model_checks = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert model_checks <= {item["name"] for item in checks}
    assert {index.name for index in table.indexes} <= {item["name"] for item in indexes}


async def _insert_legacy_task_operation(engine: AsyncEngine) -> uuid.UUID:
    legacy_id = uuid.uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO runtime.tool_operation "
                "(id, tenant_id, owner_type, owner_task_execution_id, actor_user_id, "
                " source_tool_call_id, completion_mode, status, task_snapshot_hash, "
                " submission_json, input_hash) "
                "VALUES (:id, 'legacy-tenant', 'TASK', :task, :actor, 'legacy-call', "
                " 'JOIN', 'COMPLETED', 'sha256:legacy', '{\"legacy\": true}'::jsonb, "
                " 'sha256:legacy')"
            ),
            {"id": legacy_id, "task": uuid.uuid4(), "actor": uuid.uuid4()},
        )
    return legacy_id


async def _insert_active_local_skill(engine: AsyncEngine) -> uuid.UUID:
    conversation, run, operation = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO runtime.conversation (id, tenant_id, user_id, agent_id) "
                "VALUES (:id, 'legacy-tenant', :user, :agent)"
            ),
            {"id": conversation, "user": uuid.uuid4(), "agent": uuid.uuid4()},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO runtime.run_record "
                "(id, tenant_id, conversation_id, user_id, agent_id, status, input_text, trace_id) "
                "VALUES (:id, 'legacy-tenant', :conversation, :user, :agent, 'WAITING_TOOL', "
                " 'probe', 'legacy-trace')"
            ),
            {"id": run, "conversation": conversation, "user": uuid.uuid4(), "agent": uuid.uuid4()},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO runtime.tool_operation "
                "(id, tenant_id, run_id, owner_type, actor_user_id, source_tool_call_id, "
                " operation_kind, completion_mode, status, task_snapshot_hash, submission_json, "
                " input_hash, execution_owner, execution_epoch, execution_lease_until) "
                "VALUES (:id, 'legacy-tenant', :run, 'RUN', :actor, 'local-call', "
                " 'LOCAL_SKILL', 'JOIN', 'RUNNING', 'sha256:local', '{}'::jsonb, "
                " 'sha256:local', 'owner-a', 1, now() + interval '1 minute')"
            ),
            {"id": operation, "run": run, "actor": uuid.uuid4()},
        )
    return operation


async def _assert_active_index_plan(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.execute(sa.text("""
            INSERT INTO runtime.tool_operation
            (id, tenant_id, owner_type, owner_task_execution_id, actor_user_id,
             source_tool_call_id, completion_mode, status, task_snapshot_hash,
             submission_json, input_hash)
            SELECT gen_random_uuid(), 'legacy-tenant', 'TASK', gen_random_uuid(),
                   gen_random_uuid(), 'done', 'JOIN', 'COMPLETED', 'hash', '{}', 'hash'
            FROM generate_series(1, 5000)
        """))
        await connection.execute(sa.text("ANALYZE runtime.tool_operation"))
        plan = await connection.scalars(sa.text("""
            EXPLAIN (ANALYZE, BUFFERS) SELECT id FROM runtime.tool_operation
            WHERE operation_kind=:kind AND status=:status AND NOT is_deleted
              AND execution_lease_until IS NOT NULL AND execution_lease_until < now()
            ORDER BY execution_lease_until, id LIMIT 64
        """), {"kind": "LOCAL_SKILL", "status": "RUNNING"})
        assert "ix_tool_operation_local_skill_lease" in " ".join(plan)


async def _assert_legacy_operation_and_index(engine: AsyncEngine, legacy_id: uuid.UUID) -> None:
    async with engine.connect() as connection:
        legacy = (
            await connection.execute(
                sa.text(
                    "SELECT operation_kind, execution_owner, execution_epoch, "
                    "execution_lease_until, result_event_id "
                    "FROM runtime.tool_operation WHERE id = :id"
                ),
                {"id": legacy_id},
            )
        ).one()
        index_def = await connection.scalar(
            sa.text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname='runtime' "
                "AND tablename='tool_operation' "
                "AND indexname='ix_tool_operation_local_skill_lease'"
            )
        )
    assert tuple(legacy) == ("TASK", None, None, None, None)
    assert "operation_kind" in str(index_def)
    assert "execution_lease_until" in str(index_def)
    assert "WHERE" in str(index_def)
    assert "RUNNING" in str(index_def) and "LOCAL_SKILL" in str(index_def)
    assert "(execution_lease_until, id)" in str(index_def)


async def test_0073_migration_legacy_defaults_constraints_and_rollback(
    async_tool_datastore, tmp_path: Path
) -> None:
    info = async_tool_datastore
    downgraded = await _migrate(info, tmp_path, "downgrade", "0072")
    assert downgraded.returncode == 0, downgraded.stderr[-2000:]
    engine = create_async_engine(info["database_url"])
    try:
        legacy_id = await _insert_legacy_task_operation(engine)
        upgraded = await _migrate(info, tmp_path, "upgrade", "0073")
        assert upgraded.returncode == 0, upgraded.stderr[-2000:]
        await _assert_schema_parity(engine)
        await _assert_legacy_operation_and_index(engine, legacy_id)
        await _insert_active_local_skill(engine)
        await _assert_active_index_plan(engine)
        blocked = await _migrate(info, tmp_path, "downgrade", "0072")
        assert blocked.returncode != 0
        assert "LOCAL_SKILL_DRAIN_REQUIRED" in blocked.stderr
        async with engine.begin() as connection:
            await connection.execute(
                sa.text(
                    "UPDATE runtime.tool_operation SET status='COMPLETED' "
                    "WHERE operation_kind='LOCAL_SKILL' AND source_tool_call_id='local-call'"
                )
            )
        rolled_back = await _migrate(info, tmp_path, "downgrade", "0072")
        assert rolled_back.returncode == 0, rolled_back.stderr[-2000:]
        async with engine.connect() as connection:
            remaining = {
                str(row[0])
                for row in await connection.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema='runtime' AND table_name='tool_operation'"
                    )
                )
            }
        assert "operation_kind" not in remaining and "result_event_id" not in remaining
        reupgraded = await _migrate(info, tmp_path, "upgrade", "0073")
        assert reupgraded.returncode == 0, reupgraded.stderr[-2000:]
        noop = await _migrate(info, tmp_path, "upgrade", "0073")
        assert noop.returncode == 0, noop.stderr[-2000:]
        async with engine.connect() as connection:
            assert await connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == "0073"
    finally:
        await engine.dispose()


async def test_claim_reads_clock_and_duplicate_together_after_locking_run(tenant: TenantContext) -> None:
    run = await _seed_run(tenant)
    with _capture_sql(get_engine()) as statements:
        first = await _claim(run)
        duplicate = await _claim(run)
    assert first.id == duplicate.id
    lock, lookup, insert, retry_lock, retry_lookup = statements
    assert lock == retry_lock and lookup == retry_lookup
    assert lock.index("FOR UPDATE OF conversation") < lock.index("FOR UPDATE OF run_record")
    assert lock.count("FROM runtime.run_record") == 1
    assert "runtime.conversation.id = runtime.run_record.conversation_id" in lock
    assert "SKIP LOCKED" not in lock and "runtime.tool_operation" not in lock
    assert "statement_timestamp()" in lookup and "LEFT OUTER JOIN runtime.tool_operation" in lookup
    assert insert.startswith("INSERT INTO runtime.tool_operation")


@pytest.mark.parametrize("change", ["duplicate", "expire", "cancel"])
async def test_claim_rechecks_facts_committed_while_waiting_for_conversation(
    tenant: TenantContext, change: Literal["duplicate", "expire", "cancel"],
) -> None:
    run = await _seed_run(tenant)
    engine = get_engine()
    async with engine.begin() as holder:
        if change == "cancel":
            await holder.execute(sa.select(Conversation.id).where(
                Conversation.tenant_id == tenant.tenant_id, Conversation.id == run.conversation_id,
            ).with_for_update())
        else:
            # 用外层事务延迟首次登记的提交，直到 PostgreSQL 确认第二次领取已在等锁。
            operation = await _claim(run, factory=async_sessionmaker(holder, expire_on_commit=False))
        pid = await holder.scalar(sa.select(sa.func.pg_backend_pid()))
        assert isinstance(pid, int)
        claim = asyncio.create_task(_claim(run))
        try:
            await _wait_for_lock_waiter(engine, holder_pid=pid)
            scope = (RunRecord.tenant_id == tenant.tenant_id, RunRecord.id == run.id)
            if change == "cancel":
                # 持会话锁的一方必须仍能获得 Run 行锁并提交取消。
                free_run = sa.select(RunRecord.id).where(*scope).with_for_update(nowait=True)
                assert await holder.scalar(free_run) == run.id
                await holder.execute(sa.update(RunRecord).where(*scope).values(cancel_requested=True))
            if change == "expire":
                await holder.execute(sa.update(RunRecord).where(*scope).values(
                    lease_until=sa.func.statement_timestamp(),
                ))
            await holder.commit()
            if change == "duplicate":
                assert (await asyncio.wait_for(claim, timeout=5)).id == operation.id
            else:
                reason = "lease" if change == "expire" else "cancelled"
                with pytest.raises(LocalSkillFenceRejected, match=reason):
                    await asyncio.wait_for(claim, timeout=5)
        finally:
            if not claim.done():
                claim.cancel()
                await asyncio.gather(claim, return_exceptions=True)


async def test_operation_fence_uses_database_time_after_operation_lock(tenant: TenantContext) -> None:
    run = await _seed_run(tenant)
    operation = await _claim(run)
    await _waiting(run)
    owner = replace(_owner(operation), run_id=run.id)
    factory, engine = get_session_factory(), get_engine()
    with _capture_sql(engine) as statements:
        await verify_local_skill_owner(factory, owner)
    assert len(statements) == 2
    assert "FOR UPDATE" in statements[1] and "clock_timestamp()" in statements[1]
    async with engine.begin() as holder:
        scope = (ToolOperation.tenant_id == run.tenant_id, ToolOperation.id == operation.id)
        await holder.execute(sa.select(ToolOperation.id).where(*scope).with_for_update())
        pid = await holder.scalar(sa.select(sa.func.pg_backend_pid()))
        assert isinstance(pid, int)
        check = asyncio.create_task(verify_local_skill_owner(factory, owner))
        try:
            await _wait_for_lock_waiter(engine, holder_pid=pid)
            # 此时校验语句已启动。把租约截止设为此刻，使用语句开始时间会误放行。
            await holder.execute(sa.update(ToolOperation).where(*scope).values(
                execution_lease_until=sa.func.clock_timestamp(),
            ))
            await holder.commit()
            with pytest.raises(LocalSkillFenceRejected, match="lease"):
                await asyncio.wait_for(check, timeout=5)
        finally:
            if not check.done():
                check.cancel()
                await asyncio.gather(check, return_exceptions=True)


async def test_claim_local_skill_operation_fences_run_and_is_idempotent(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    operation = await _claim(run, now=now)
    assert operation.operation_kind is OperationKind.LOCAL_SKILL
    assert operation.owner_type == "RUN" and operation.run_id == run.id
    assert operation.completion_mode.value == "JOIN"
    assert operation.status is OperationStatus.RUNNING
    assert operation.execution_owner == run.lease_owner and operation.execution_epoch == 1
    assert operation.execution_lease_until == now + timedelta(seconds=60)
    assert operation.result_event_id is None
    assert operation.task_snapshot_hash.startswith("sha256:")
    assert operation.source_tool_call_id == "call-1" and "tool_call_id" not in operation.submission_json

    duplicate = await _claim(run, now=now)
    assert duplicate.id == operation.id
    with pytest.raises(AppError) as mismatch:
        await _claim(run, input_hash="sha256:" + "b" * 64, now=now)
    assert mismatch.value.code == ErrorCode.IDEMPOTENCY_MISMATCH
    assert await _event_count(tenant.tenant_id) == 0

    stale_identity = ExecutionIdentity(
        run.tenant_id, run.id, run.lease_owner or "", run.execution_epoch - 1
    )
    with pytest.raises(LocalSkillFenceRejected):
        await claim_local_skill_operation(
            get_session_factory(),
            stale_identity,
            actor_user_id=run.user_id,
            source_tool_call_id="call-stale",
            input_hash=INPUT_HASH,
            submission_json={"tool_call_id": "call-stale"},
            lease_sec=60,
            now=now,
        )
    with pytest.raises(LocalSkillFenceRejected):
        await _claim(run, call_id="call-expired", now=now + timedelta(seconds=120))
    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(ToolOperation)
            .where(ToolOperation.tenant_id == tenant.tenant_id)
        )
    assert count == 1


async def test_claim_constraints_reject_missing_ownership_and_duplicate_calls(
    tenant: TenantContext,
) -> None:
    run = await _seed_run(tenant)
    await _claim(run)
    base = {
        "tenant_id": run.tenant_id,
        "run_id": run.id,
        "owner_type": "RUN",
        "actor_user_id": run.user_id,
        "source_tool_call_id": "duplicate-call",
        "completion_mode": "JOIN",
        "status": "RUNNING",
        "task_snapshot_hash": "sha256:x",
        "submission_json": {},
        "input_hash": "sha256:x",
    }
    async with get_session_factory()() as session:
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await session.execute(
                    ToolOperation.__table__.insert().values(
                        **{
                            **base,
                            "operation_kind": "LOCAL_SKILL",
                            "source_tool_call_id": "call-1",
                            "execution_owner": "owner-b",
                            "execution_epoch": 1,
                            "execution_lease_until": datetime.now(UTC) + timedelta(minutes=1),
                        }
                    )
                )
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await session.execute(
                    ToolOperation.__table__.insert().values(
                        **{
                            **base,
                            "operation_kind": "LOCAL_SKILL",
                            "execution_owner": None,
                            "execution_epoch": None,
                            "execution_lease_until": None,
                        }
                    )
                )
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await session.execute(
                    ToolOperation.__table__.insert().values(
                        **{
                            **base,
                            "operation_kind": "LOCAL_SKILL",
                            "execution_owner": "owner-b",
                            "execution_epoch": 0,
                            "execution_lease_until": datetime.now(UTC) + timedelta(minutes=1),
                        }
                    )
                )
        session.add(
            ToolOperation(
                **{
                    **base,
                    "source_tool_call_id": "call-1",
                    "operation_kind": "LOCAL_SKILL",
                    "execution_owner": "owner-b",
                    "execution_epoch": 1,
                    "execution_lease_until": datetime.now(UTC) + timedelta(minutes=1),
                }
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


async def test_bad_deferred_audit_timestamp_does_not_block_result(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    frozen = {
        "source_run_epoch": run.execution_epoch, "skill_key": "demo",
        "trust": {"execution_id": "exec-1", "registerable": True, "outputs": []},
    }
    pending = {
        "started_at": "2026-12-20T08:15:00", "prepared_args_hash": INPUT_HASH,
        "args_preview_json": {"region": "north"},
    }
    operation = await claim_local_skill_operation(
        get_session_factory(), ExecutionIdentity.of(run), actor_user_id=run.user_id,
        source_tool_call_id="call-1", input_hash=INPUT_HASH, lease_sec=60, now=now,
        submission_json={**frozen, "audit": pending},
    )
    await _waiting(run)
    with _capture_sql(get_engine()) as statements:
        event_id = await commit_local_skill_result(
            get_session_factory(), _owner(operation), _completed("call-1"), now=now,
        )
    updates = [sql for sql in statements if "UPDATE runtime.tool_operation SET" in sql]
    assert len(updates) == 1 and "submission_json" in updates[0] and "result_event_id" in updates[0]
    stored = await _fetch_operation(operation.id)
    assert stored.result_event_id == event_id and stored.submission_json == frozen
    async with get_session_factory()() as session:
        audit = await session.scalar(sa.select(ToolCallAudit).where(
            ToolCallAudit.tenant_id == run.tenant_id, ToolCallAudit.run_id == run.id,
        ))
        assert audit is not None and audit.latency_ms == 0 and audit.start_time == now
        assert audit.prepared_args_hash == INPUT_HASH
        assert audit.args_preview_json == pending["args_preview_json"]


async def test_failed_audit_rolls_back_local_result_and_keeps_audit(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    # 超长工具种类由 PostgreSQL 在审计 INSERT 时拒绝，覆盖保存点回退后的外层事务。
    submission = {"audit": {"started_at": now.isoformat(), "tool_kind": "x" * 256}}
    operation = await claim_local_skill_operation(
        get_session_factory(), ExecutionIdentity.of(run), actor_user_id=run.user_id,
        source_tool_call_id="call-1", input_hash=INPUT_HASH, lease_sec=60, now=now,
        submission_json=submission,
    )
    await _waiting(run)
    with pytest.raises(AuditWriteError, match="tool_call_audit"):
        await commit_local_skill_result(
            get_session_factory(), _owner(operation), _completed("call-1"), now=now,
        )
    stored = await _fetch_operation(operation.id)
    assert stored.status is OperationStatus.RUNNING and stored.result_event_id is None
    assert stored.submission_json == submission
    assert await _event_count(tenant.tenant_id) == 0
    async with get_session_factory()() as session:
        assert await session.scalar(sa.select(ToolCallAudit.id).where(
            ToolCallAudit.tenant_id == run.tenant_id, ToolCallAudit.run_id == run.id,
        )) is None


async def test_commit_local_skill_result_writes_canonical_tool_call_once(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    operation = await _claim(run, now=now)
    owner = _owner(operation)
    await _waiting(run)
    await verify_local_skill_owner(get_session_factory(), owner, now=now + timedelta(seconds=1))
    completed = _completed("call-1")
    event_id = await commit_local_skill_result(
        get_session_factory(), owner, completed, now=now + timedelta(seconds=1),
    )
    duplicate = await commit_local_skill_result(
        get_session_factory(), owner, completed, now=now + timedelta(seconds=2),
    )
    assert duplicate == event_id
    assert await _event_count(tenant.tenant_id) == 1
    async with get_session_factory()() as session:
        event = await session.get(CanonicalEvent, event_id)
        assert event is not None
        assert event.event_type == "TOOL_CALL"
        assert event.stream_type == "tool.completed"
        assert event.run_id == run.id and event.conversation_id == run.conversation_id
        payload = event.payload_json
        assert payload["tool_call_id"] == "call-1"
        assert payload["tool_name"] == "execute"
        assert payload["status"] == "OK"
        assert payload["content"] == completed.content
        assert payload["outcome"]["business_status"] == "SUCCEEDED"
        assert payload["preview"] == completed.content
        assert "artifact_id" not in payload
        stored, projected, size, full_size = (await session.execute(
            sa.select(
                sa.type_coerce(CanonicalEvent.payload_json, JSONB),
                CanonicalEvent.payload_json,
                sa.func.pg_column_size(CanonicalEvent.payload_json),
                sa.func.pg_column_size(sa.literal(payload, type_=JSONB)),
            ).where(
                CanonicalEvent.tenant_id == tenant.tenant_id,
                CanonicalEvent.payload_json["tool_call_id"].astext == "call-1",
            )
        )).one()
        assert stored["content_is_preview"] is True and "content" not in stored and size < full_size
        assert projected == payload and "content_is_preview" not in projected
    row = await _fetch_operation(operation.id)
    assert row.status is OperationStatus.COMPLETED
    assert row.result_event_id == event_id
    assert row.completed_at == now + timedelta(seconds=1)
    assert row.execution_owner == owner.owner and row.execution_epoch == owner.epoch


async def test_commit_local_skill_result_validates_payload_binding_and_artifact_ref(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    operation = await _claim(run, now=now)
    owner = _owner(operation)
    await _waiting(run)
    with pytest.raises(AppError) as mismatch:
        await commit_local_skill_result(
            get_session_factory(),
            owner,
            _completed("other-call"),
            now=now + timedelta(seconds=1),
        )
    assert mismatch.value.code == ErrorCode.TOOL_RESULT_BINDING_MISMATCH
    assert await _event_count(tenant.tenant_id) == 0

    artifact = uuid.uuid4()
    completed = _completed(
        "call-1",
        content=json.dumps({"artifact": {"artifact_id": str(artifact)}}),
        artifacts=(
            ToolEventArtifact(
                artifact_id=str(artifact),
                role="RESULT",
                media_type="text/plain",
                checksum="sha256:" + "c" * 64,
                size=10,
            ),
        ),
    )
    payload = local_skill_result_payload(completed)
    assert payload["artifact_id"] == str(artifact) and "preview" not in payload
    assert "error_code" not in payload["outcome"] and "filename" not in payload["artifacts"][0]
    assert ToolCompletedEvent.model_validate({
        key: value for key, value in payload.items() if key in ToolCompletedEvent.model_fields
    }) == completed
    event_id = await commit_local_skill_result(
        get_session_factory(),
        owner,
        completed,
        now=now + timedelta(seconds=1),
    )
    async with get_session_factory()() as session:
        event = await session.get(CanonicalEvent, event_id)
        assert event is not None and event.artifact_id == artifact
        assert event.payload_json["artifact_id"] == str(artifact)
        assert event.payload_json["artifacts"][0]["artifact_id"] == str(artifact)
        assert "preview" not in event.payload_json


def test_local_skill_result_preview_is_bounded_unless_provided() -> None:
    long_text = "x" * 9000
    long_payload = local_skill_result_payload(_completed("call-long", content=long_text))
    assert "已省略" in str(long_payload["preview"])
    explicit = local_skill_result_payload(
        _completed("call-long", content=long_text), preview="bounded"
    )
    assert explicit["preview"] == "bounded"


@pytest.mark.parametrize(
    ("mutate", "call_id"),
    [
        ("owner", "call-owner"),
        ("epoch", "call-epoch"),
        ("lease", "call-lease"),
        ("running", "call-running"),
        ("cancel_run", "call-cancel-run"),
        ("cancel_operation", "call-cancel-op"),
        ("terminal_run", "call-terminal"),
        ("deadline", "call-deadline"),
    ],
)
async def test_commit_rejects_stale_owner_epoch_lease_and_invalid_run_state(
    tenant: TenantContext, mutate: str, call_id: str
) -> None:
    await _assert_stale_commit_rejected(
        tenant, datetime.now(UTC), call_id=call_id, mutate=mutate
    )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("completed", "existing local Skill operation is not claimable"),
        ("cancelled", "existing local Skill operation is not claimable"),
        ("other_owner", "existing local Skill operation is not claimable"),
        ("expired", "existing local Skill operation is not claimable"),
    ],
)
async def test_duplicate_claim_rejects_non_live_or_foreign_operations(
    tenant: TenantContext, mutation: str, expected: str
) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, start=now)
    operation = await _claim(run, now=now)
    values: dict[str, Any] = {}
    if mutation == "completed":
        values = {"status": OperationStatus.COMPLETED}
    elif mutation == "cancelled":
        values = {"cancel_requested": True}
    elif mutation == "other_owner":
        values = {"execution_owner": "owner-other"}
    elif mutation == "expired":
        values = {"execution_lease_until": now - timedelta(seconds=1)}
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation).where(ToolOperation.id == operation.id).values(**values)
        )
    with pytest.raises(LocalSkillFenceRejected, match=expected):
        await _claim(run, now=now)
