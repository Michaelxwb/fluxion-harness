"""S-01 / S-02: task family propagation and frozen learning settings (TASK-001)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import sqlalchemy as sa
from muad_agent_core.model import ModelMessage, ModelRole, ModelToolCall
from muad_agent_core.tools import AssistantTurn, ToolCall, ToolCompleted, not_applicable_outcome
from muad_agent_runtime.application.context_settings import frozen_learning_payload, learning_of
from muad_agent_runtime.application.executor import (
    ExecutorRequest,
    _ExecutorEventEmitter,
    skill_family_from_tool_calls,
)
from muad_agent_runtime.application.memory_cache import MemoryCandidateCache
from muad_agent_runtime.application.memory_context import MemoryContextLoader
from muad_agent_runtime.application.memory_queries import MemoryQueries, MemoryReadScope
from muad_agent_runtime.application.run_events import DeltaWindow
from muad_agent_runtime.application.run_service import build_snapshot
from muad_agent_runtime.application.task_family import derive_task_family
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import MemoryScope, UserMemory
from muad_contracts import ResolvedAgent, ResolveDefinitionResponse, ResolvedModel
from muad_contracts.platform_settings import MemoryPolicySettings, parse_platform_settings

AGENT_ID = uuid.uuid4()


def test_skill_family_from_tool_calls() -> None:
    call = ModelToolCall(
        id="c1",
        name="execute",
        arguments={"target": "skill", "skill_key": "demo", "input": {}},
    )
    alias = ModelToolCall(id="c2", name="run_skill_script", arguments={"skill_key": "demo"})
    unrelated = ModelToolCall(id="c3", name="load_skill", arguments={"target": "skill", "skill_key": "demo"})
    assert skill_family_from_tool_calls([call]) == "skill:demo"
    assert skill_family_from_tool_calls([unrelated, alias]) is None
    assert skill_family_from_tool_calls([unrelated]) is None
    assert skill_family_from_tool_calls([]) is None


def test_long_skill_keys_have_distinct_bounded_families_on_call_and_replay() -> None:
    def family(key: str) -> str:
        arguments = {"target": "skill", "skill_key": key}
        call = ModelToolCall(id="c1", name="execute", arguments=arguments)
        result = skill_family_from_tool_calls([call])
        events = [
            {"event_type": "ASSISTANT_TURN", "payload": {"tool_calls": [
                {"id": "c1", "name": "execute", "arguments": arguments},
            ]}},
            {"event_type": "TOOL_CALL", "payload": {"tool_call_id": "c1", "status": "OK"}},
        ]
        assert result == derive_task_family(events, agent_id="a")
        assert result is not None and len(result) <= 64
        return result

    assert family("s" * 58) == "skill:" + "s" * 58
    assert family("s" * 59).startswith("skill-hash:")
    assert family("s" * 127 + "a") != family("s" * 127 + "b")


async def _seed(tenant: str, user: uuid.UUID) -> None:
    expires = datetime.now(UTC) + timedelta(days=365)
    async with get_session_factory()() as session:
        session.add(MemoryScope(tenant_id=tenant, user_id=user, revision=1))
        rows = [
            ("exp.skill", "skill:demo", "ACTIVE", "skill 族经验：逐项核对"),
            ("exp.agent", f"agent:{AGENT_ID}", "ACTIVE", "agent 族经验：先确认目标"),
            ("exp.proposed", "skill:demo", "PROPOSED", "尚未激活"),
        ]
        for key, signature, state, value in rows:
            session.add(
                UserMemory(
                    tenant_id=tenant,
                    user_id=user,
                    memory_key=key,
                    category="PROCEDURE",
                    content_json={"value": value},
                    author="AGENT",
                    confidence=2,
                    explicit_request=False,
                    expires_at=expires,
                    activation_state=state,
                    task_signature=signature,
                    trigger_text="不会命中这个问题",
                )
            )
        await session.commit()


async def _keys(
    tenant: str, user: uuid.UUID, family: str | None, *, enabled: bool, next_family: str | None = None,
) -> list[str]:
    factory = get_session_factory()
    cache = MemoryCandidateCache(
        MemoryQueries(factory),
        scope=MemoryReadScope(tenant_id=tenant, user_id=user),
        run_id=uuid.uuid4(),
    )
    loader = MemoryContextLoader(
        cache,
        settings=MemoryPolicySettings(),
        query="处理一下",
        learning_enabled=enabled,
    )
    if family is not None:
        loader.set_task_family(family)
    if next_family is not None:
        loader.set_task_family(next_family)
    component = await loader.refresh()
    assert component is not None
    return [item.record.memory_key for item in component.block.items]


async def _cleanup(tenant: str) -> None:
    async with get_session_factory()() as session:
        await session.execute(sa.delete(UserMemory).where(UserMemory.tenant_id == tenant))
        await session.execute(sa.delete(MemoryScope).where(MemoryScope.tenant_id == tenant))
        await session.commit()


async def test_s01_family_lane_follows_skill_and_agent_fallback(database_guard: None) -> None:
    tenant, user = f"family-{uuid.uuid4()}", uuid.uuid4()
    await _seed(tenant, user)
    try:
        skill_keys = await _keys(tenant, user, "skill:demo", enabled=True)
        assert "exp.skill" in skill_keys
        assert "exp.agent" not in skill_keys
        assert "exp.proposed" not in skill_keys
        assert await _keys(tenant, user, "skill:demo", enabled=True, next_family="skill:later") == skill_keys
        switched = await _keys(tenant, user, f"agent:{AGENT_ID}", enabled=True, next_family="skill:demo")
        assert switched == skill_keys

        agent_keys = await _keys(tenant, user, f"agent:{AGENT_ID}", enabled=True)
        assert "exp.agent" in agent_keys
        assert "exp.skill" not in agent_keys

        # learning 关闭：经验一律不注入。
        disabled = await _keys(tenant, user, "skill:demo", enabled=False)
        assert "exp.skill" not in disabled and "exp.agent" not in disabled
    finally:
        await _cleanup(tenant)


def _definition() -> ResolveDefinitionResponse:
    return ResolveDefinitionResponse(
        agent=ResolvedAgent(id=AGENT_ID, key="demo", revision=1, instructions="fixed", runtime_config={}),
        model=ResolvedModel(id=uuid.uuid4(), revision=1, model_id="probe", base_url="http://127.0.0.1:1"),
    )


def test_s02_freezes_learning_settings_into_snapshot() -> None:
    settings = parse_platform_settings({"learning": {"learning_enabled": True, "retrieval_min_score": 0.7}})
    payload = frozen_learning_payload(settings.learning)
    assert payload["learning_enabled"] is True
    assert payload["retrieval_min_score"] == 0.7
    assert payload["retrieval_preference_items"] == 3

    snapshot = build_snapshot(tenant_id="t", resolved=_definition(), learning=payload)
    frozen = learning_of(snapshot.policy_json)
    assert frozen.enabled is True
    assert frozen.min_score == 0.7

    # 旧 Snapshot 缺 learning 段：回落默认（关闭）。
    assert learning_of({}).enabled is False


async def test_emitter_switches_task_family_only_after_successful_skill_turn() -> None:
    """真实发射器路径：只有 skill 工具**成功完成**后才切换 loader 族。"""
    calls: list[str] = []

    class _Loader:
        def set_task_family(self, family: str) -> None:
            calls.append(family)

    async def cancelled() -> bool:
        return False

    resolved = _definition()
    emitter = _ExecutorEventEmitter(
        queue=asyncio.Queue(),
        window=DeltaWindow(flush_interval_sec=0.05, flush_bytes=4096),
        request=ExecutorRequest(resolved.agent, resolved.model, "", cancelled),
        model_trace=None,
        memory=SimpleNamespace(loader=_Loader()),
    )

    def skill_turn(call_id: str) -> AssistantTurn:
        arguments = {"target": "skill", "skill_key": "demo"}
        call = ModelToolCall(call_id, "execute", arguments)
        return AssistantTurn(
            ModelMessage(role=ModelRole.ASSISTANT, content="", tool_calls=[call]),
            (ToolCall(call_id, "execute", "execute", arguments),),
        )

    await emitter.on_assistant_turn(skill_turn("c1"))
    assert calls == []
    await emitter.on_tool_completed(
        ToolCompleted("c1", "execute", "ERROR", not_applicable_outcome(), "")
    )
    assert calls == []
    await emitter.on_assistant_turn(skill_turn("c2"))
    assert calls == []
    await emitter.on_tool_completed(
        ToolCompleted("c2", "execute", "OK", not_applicable_outcome(), "")
    )
    assert calls == ["skill:demo"]
