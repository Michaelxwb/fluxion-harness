"""S-02: only consecutive, identical committed memory attributions are reused."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.executor import ExecutorRequest, ExecutorRunContext, _memory_runtime_for
from muad_agent_runtime.application.memory_cache import MemoryCandidateCache
from muad_agent_runtime.application.memory_context import (
    InjectionAttribution,
    InjectionItem,
    MemoryContextLoader,
)
from muad_agent_runtime.application.memory_injection_log import MemoryInjectionLog
from muad_agent_runtime.application.memory_queries import MemoryQueries, MemoryReadScope
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    MemoryScope,
    UserMemory,
)
from muad_contracts import ResolveDefinitionResponse
from muad_contracts.platform_settings import MemoryPolicySettings

from agent_runtime.conftest import FakeResolveClient, TenantContext
from agent_runtime.test_clock_and_checkpoint_folding import _capture_sql
from agent_runtime.test_context_protection import _seed_checkpoint


async def _seed(tenant: str, user: uuid.UUID) -> None:
    async with get_session_factory()() as session:
        session.add(MemoryScope(tenant_id=tenant, user_id=user, revision=1))
        session.add(
            UserMemory(
                tenant_id=tenant,
                user_id=user,
                memory_key="pref.briefing",
                category="PREFERENCE",
                content_json={"value": "简报先给结论"},
                author="USER",
                explicit_request=True,
                confirmation_event_id=uuid.uuid4(),
            )
        )
        session.add(
            UserMemory(
                tenant_id=tenant,
                user_id=user,
                memory_key="fact.customer-format",
                category="EXPLICIT",
                content_json={"value": "客户报表用表格"},
                author="USER",
                explicit_request=True,
                confirmation_event_id=uuid.uuid4(),
            )
        )
        await session.commit()


async def _cleanup(tenant: str) -> None:
    async with get_session_factory()() as session:
        await session.execute(sa.delete(CanonicalEvent).where(CanonicalEvent.tenant_id == tenant))
        await session.execute(sa.delete(UserMemory).where(UserMemory.tenant_id == tenant))
        await session.execute(sa.delete(MemoryScope).where(MemoryScope.tenant_id == tenant))
        await session.execute(sa.delete(Conversation).where(Conversation.tenant_id == tenant))
        await session.commit()


async def _events(tenant: str, run_id: uuid.UUID) -> list[CanonicalEvent]:
    async with get_session_factory()() as session:
        return list(
            (
                await session.scalars(
                    sa.select(CanonicalEvent)
                    .where(
                        CanonicalEvent.tenant_id == tenant,
                        CanonicalEvent.run_id == run_id,
                        CanonicalEvent.event_type == "MEMORY_INJECTED",
                    )
                    .order_by(CanonicalEvent.seq)
                )
            ).all()
        )


async def test_s02_attribution_matches_selection_and_dedupes_by_hash(
    database_guard: None,
) -> None:
    tenant = f"attrib-{uuid.uuid4()}"
    user, conversation_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            Conversation(id=conversation_id, tenant_id=tenant, user_id=user, agent_id=uuid.uuid4())
        )
        await session.commit()
    await _seed(tenant, user)
    try:
        factory = get_session_factory()
        queries = MemoryQueries(factory)
        scope = MemoryReadScope(tenant_id=tenant, user_id=user)
        cache = MemoryCandidateCache(queries, scope=scope, run_id=run_id)
        log = MemoryInjectionLog(
            factory, tenant_id=tenant, conversation_id=conversation_id, run_id=run_id
        )
        loader = MemoryContextLoader(
            cache,
            settings=MemoryPolicySettings(),
            query="客户报表",
            on_attribution=log.record,
        )

        component = await loader.refresh()
        assert component is not None
        selected = {(item.record.memory_key, item.record.version) for item in component.block.items}
        rows = await _events(tenant, run_id)
        assert len(rows) == 1
        payload = rows[0].payload_json
        attributed = {(item["memory_key"], item["version"]) for item in payload["items"]}
        assert attributed == selected
        assert all(item["decision"] == "INJECTED" for item in payload["items"])
        assert all(isinstance(item["score"], (int, float)) for item in payload["items"])
        assert payload["dropped"] == {"count": 0, "bytes": 0}
        assert payload["diagnostics"]["learning_enabled"] is True
        assert isinstance(payload["diagnostics"]["min_score"], (int, float))
        assert all(
            item["channel"] in {"PREFERENCE", "TEXT", "FAMILY", "TASK_STATE"}
            for item in payload["items"]
        )
        assert payload["selection_hash"]

        # 选择未变化：第二次刷新不新增事件。
        second = await loader.refresh()
        assert second is not None
        assert len(await _events(tenant, run_id)) == 1

        # 记忆版本变化 ⇒ 选择 hash 变化 ⇒ 追加一条归因。
        async with factory() as session:
            await session.execute(
                sa.update(UserMemory)
                .where(
                    UserMemory.tenant_id == tenant,
                    UserMemory.memory_key == "fact.customer-format",
                )
                .values(version=2)
            )
            await session.execute(
                sa.update(MemoryScope)
                .where(MemoryScope.tenant_id == tenant, MemoryScope.user_id == user)
                .values(revision=2)
            )
            await session.commit()
        third = await loader.refresh()
        assert third is not None
        rows = await _events(tenant, run_id)
        assert len(rows) == 2
        assert rows[0].payload_json["selection_hash"] != rows[1].payload_json["selection_hash"]
    finally:
        await _cleanup(tenant)


@pytest.mark.integration
async def test_resume_reuses_only_latest_attribution_and_still_loads_current_memory(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
) -> None:
    run, snapshot = await _seed_checkpoint(tenant, resolved)
    request = ExecutorRequest(
        agent=resolved.agent, model=resolved.model, input_text="客户报表",
        is_cancel_requested=lambda: asyncio.sleep(0, result=False),
        run_context=ExecutorRunContext(run.tenant_id, run.id, run.conversation_id, run.user_id),
    )

    async def refresh() -> list[str]:
        async with get_session_factory()() as session:
            service = RunService(
                session, FakeResolveClient(response=resolved), "local", NullPlatformSettingsClient(),
                supervisor=ExecutionSupervisor(),
            )
            restored = await service._restore_request(run, request, None, snapshot.policy_json)
        assert restored.active_skills == ("weather",)
        memory = _memory_runtime_for(restored)
        assert memory is not None
        with _capture_sql(get_engine()) as statements:
            assert await memory.loader.refresh() is not None
        return statements

    await refresh()
    repeated = await refresh()
    assert len(repeated) == 1 and "runtime.user_memory" in repeated[0], repeated
    await _seed(run.tenant_id, run.user_id)
    await refresh()
    assert len(await refresh()) == 1
    async with get_session_factory().begin() as session:
        await session.execute(
            sa.update(UserMemory).where(UserMemory.tenant_id == run.tenant_id).values(enabled=False)
        )
        await session.execute(
            sa.update(MemoryScope).where(MemoryScope.tenant_id == run.tenant_id).values(revision=2)
        )
    await refresh()
    rows = await _events(run.tenant_id, run.id)
    assert [bool(row.payload_json["items"]) for row in rows] == [False, True, False]
    assert rows[0].payload_json == rows[2].payload_json


@pytest.mark.integration
async def test_attribution_retries_failed_write_and_compares_all_fields(tenant: TenantContext) -> None:
    factory = get_session_factory()
    conversation_id, run_id = uuid.uuid4(), uuid.uuid4()
    log = MemoryInjectionLog(
        factory, tenant_id=tenant.tenant_id, conversation_id=conversation_id, run_id=run_id,
    )
    item = InjectionItem("pref.briefing", 1, 1.0, "PREFERENCE", "INJECTED")
    first = InjectionAttribution("same-selection", (item,), 0, 0, {"min_score": 0.35})
    await log.record(first)  # No conversation yet, so the write fails before allocating a sequence.
    async with factory.begin() as session:
        session.add(Conversation(
            id=conversation_id, tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id, agent_id=tenant.agent_id,
        ))
    rescored = replace(first, items=(replace(item, score=0.5),))
    changed = replace(rescored, items=(replace(item, score=0.5, channel="TEXT"),))
    dropped = replace(changed, dropped_count=1, dropped_bytes=8)
    updated = replace(dropped, diagnostics={"min_score": 0.4})
    for attribution in (first, first, rescored, changed, dropped, updated, updated):
        await log.record(attribution)
    updated.diagnostics["learning_enabled"] = True
    await log.record(updated)
    updated.diagnostics["learning_enabled"] = 1
    await log.record(updated)
    rows = await _events(tenant.tenant_id, run_id)
    assert len(rows) == 7
    assert rows[0].payload_json["items"][0]["score"] == 1.0
    assert rows[4].payload_json["diagnostics"] == {"min_score": 0.4}
    assert rows[5].payload_json["diagnostics"]["learning_enabled"] is True
    assert type(rows[6].payload_json["diagnostics"]["learning_enabled"]) is int
