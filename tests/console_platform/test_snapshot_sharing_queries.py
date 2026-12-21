"""TASK-004: Console snapshot JOIN/diagnostics reads resolve by (tenant_id, snapshot_id)."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RuntimeSnapshot,
)
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.repositories.learning_repository import LearningRepository
from muad_console_platform.infrastructure.repositories.run_event_query_repository import (
    RunEventQueryRepository,
)

pytestmark = pytest.mark.integration


def _snapshot(tenant_id: str, *, policy: dict | None = None) -> RuntimeSnapshot:
    return RuntimeSnapshot(
        tenant_id=tenant_id,
        schema_version=1,
        agent_revision=1,
        model_revision=7,
        agent_json={"instructions": "test"},
        model_json={"model_id": "shared-model", "protocol": "OPENAI"},
        skill_catalog_json=[],
        mcp_catalog_json=[],
        policy_json=policy or {},
        prompt_template_version="1",
        content_hash="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
    )


async def _seed(tenant_id: str, policy: dict | None = None):
    factory = get_session_factory()
    conversation_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with factory() as session, session.begin():
        conversation = Conversation(
            id=conversation_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id
        )
        snapshot = _snapshot(tenant_id, policy=policy)
        session.add_all([conversation, snapshot])
        await session.flush()
        runs = []
        for index in range(2):
            run = RunRecord(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                user_id=user_id,
                agent_id=agent_id,
                snapshot_id=snapshot.id,
                status="COMPLETED",
                input_text=f"run {index}",
                trace_id=uuid.uuid4().hex,
                task_family="skill:demo",
            )
            session.add(run)
            await session.flush()
            runs.append(run.id)
            session.add(
                CanonicalEvent(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    run_id=run.id,
                    seq=10 + index,
                    event_type="MODEL_CALL_STARTED",
                    payload_json={},
                )
            )
    return snapshot.id, runs


async def test_event_detail_uses_shared_tenant_snapshot_and_rejects_foreign_or_deleted(
    tenant,
) -> None:
    factory = get_session_factory()
    snapshot_id, runs = await _seed(tenant.tenant_id)
    async with factory() as session:
        detail = await RunEventQueryRepository(session).detail(tenant.tenant_id, runs[0], 10)
        assert detail is not None and detail.model_snapshot == {
            "model": "shared-model",
            "protocol": "OPENAI",
            "model_revision": 7,
        }
        # 同租户另一 Run 引用同一共享行仍可读。
        shared = await RunEventQueryRepository(session).detail(tenant.tenant_id, runs[1], 11)
        assert shared is not None and shared.model_snapshot == detail.model_snapshot

    foreign = _snapshot(f"{tenant.tenant_id}-other")
    async with factory() as session, session.begin():
        session.add(foreign)
        await session.flush()
        foreign_id = foreign.id
        await session.execute(
            sa.update(RunRecord).where(RunRecord.id == runs[0]).values(snapshot_id=foreign_id)
        )
    async with factory() as session:
        hidden = await RunEventQueryRepository(session).detail(tenant.tenant_id, runs[0], 10)
        assert hidden is not None and hidden.model_snapshot is None

    async with factory() as session, session.begin():
        await session.execute(
            sa.update(RuntimeSnapshot).where(RuntimeSnapshot.id == snapshot_id).values(is_deleted=True)
        )
        await session.execute(
            sa.update(RunRecord).where(RunRecord.id == runs[1]).values(snapshot_id=snapshot_id)
        )
    async with factory() as session:
        deleted = await RunEventQueryRepository(session).detail(tenant.tenant_id, runs[1], 11)
        assert deleted is not None and deleted.model_snapshot is None


async def test_run_diagnostics_reads_policy_only_from_own_tenant_snapshot(tenant) -> None:
    policy = {"learning": {"learning_enabled": True, "retrieval_min_score": 0.7}}
    snapshot_id, runs = await _seed(tenant.tenant_id, policy=policy)
    factory = get_session_factory()
    async with factory() as session:
        diagnostics = await LearningRepository(session).run_diagnostics(tenant.tenant_id, runs[0])
        assert diagnostics is not None
        assert diagnostics["learning_enabled"] is True
        assert diagnostics["min_score"] == 0.7

    foreign = _snapshot(
        f"{tenant.tenant_id}-other",
        policy={"learning": {"learning_enabled": True, "retrieval_min_score": 0.1}},
    )
    async with factory() as session, session.begin():
        session.add(foreign)
        await session.flush()
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == runs[0])
            .values(snapshot_id=foreign.id)
        )
    async with factory() as session:
        diagnostics = await LearningRepository(session).run_diagnostics(tenant.tenant_id, runs[0])
        assert diagnostics is not None
        assert diagnostics["learning_enabled"] is False
    assert snapshot_id
