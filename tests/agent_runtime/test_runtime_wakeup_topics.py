"""TASK-016 reopened: scoped wake topics, commit semantics and maintenance cadence."""

from __future__ import annotations

import asyncio
from typing import Any

import sqlalchemy as sa
from muad_agent_runtime.application import memory_supervisor as supervisor_module
from muad_agent_runtime.application.memory_supervisor import MemorySupervisor
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.runtime_wakeup import (
    RuntimeWakeupHint,
    arm_runtime_commit_callback,
    arm_runtime_wakeup_on_commit,
    configure_runtime_wakeup,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Conversation, RunRecord
from muad_api import render_metrics


def _factory():
    return get_session_factory()


async def _begin(session):
    await session.execute(sa.text("SELECT 1"))


async def test_nested_savepoint_waits_for_outer_commit_and_rollback_drops() -> None:
    hint = RuntimeWakeupHint()
    configure_runtime_wakeup(hint)
    callbacks: list[str] = []
    try:
        waiter = asyncio.create_task(hint.wait(2, topic="continuation"))
        async with _factory()() as session, session.begin():
            await _begin(session)
            async with session.begin_nested():
                await _begin(session)
                arm_runtime_wakeup_on_commit(session, "continuation")
                arm_runtime_commit_callback(
                    session, key="test", callback=lambda: callbacks.append("nested")
                )
            await asyncio.sleep(0.02)
            assert not waiter.done(), "SAVEPOINT release must not publish the wake hint"
            assert callbacks == []
        await asyncio.wait_for(waiter, timeout=1)
        await asyncio.sleep(0)
        assert callbacks == ["nested"], "only the outermost commit publishes"

        rollback_waiter = asyncio.create_task(hint.wait(0.25, topic="memory"))
        async with _factory()() as session:
            await session.begin()
            await _begin(session)
            arm_runtime_wakeup_on_commit(session, "memory")
            await session.rollback()
        await asyncio.sleep(0.05)
        assert not rollback_waiter.done(), "rolled back transaction must not publish"
        await rollback_waiter
    finally:
        configure_runtime_wakeup(None)
        await hint.aclose()


async def test_session_reuse_does_not_inherit_pending_topics() -> None:
    hint = RuntimeWakeupHint()
    configure_runtime_wakeup(hint)
    try:
        stale_waiter = asyncio.create_task(hint.wait(0.25, topic="memory"))
        fresh_waiter = asyncio.create_task(hint.wait(2, topic="control"))
        async with _factory()() as session:
            await session.begin()
            await _begin(session)
            arm_runtime_wakeup_on_commit(session, "memory")
            await session.rollback()
            async with session.begin():
                await _begin(session)
                arm_runtime_wakeup_on_commit(session, "control")
        await asyncio.wait_for(fresh_waiter, timeout=1)
        await asyncio.sleep(0.05)
        assert not stale_waiter.done(), "rollback topics must not leak into next transaction"
        await stale_waiter
    finally:
        configure_runtime_wakeup(None)
        await hint.aclose()


async def test_canonical_event_commit_does_not_wake_runtime_topics() -> None:
    hint = RuntimeWakeupHint()
    configure_runtime_wakeup(hint)
    try:
        tenant_id = f"wake-{__import__('uuid').uuid4().hex[:12]}"
        async with _factory()() as session, session.begin():
            conv = Conversation(
                tenant_id=tenant_id,
                user_id=__import__("uuid").uuid4(),
                agent_id=__import__("uuid").uuid4(),
                status="ACTIVE",
                last_seq=0,
            )
            session.add(conv)
            await session.flush()
            run = RunRecord(
                tenant_id=tenant_id,
                conversation_id=conv.id,
                user_id=conv.user_id,
                agent_id=conv.agent_id,
                status="RUNNING",
                input_text="wake",
                trace_id="wake-topic-test",
            )
            session.add(run)
            await session.flush()
            waiter = asyncio.create_task(hint.wait(0.3, topic="continuation"))
            await EventWriter(session).append(
                tenant_id=tenant_id,
                conversation_id=conv.id,
                run_id=run.id,
                event_type="RUN_CREATED",
                payload={"ok": True},
            )
        await asyncio.sleep(0.05)
        assert not waiter.done(), "unrelated canonical event must not wake work pumps"
        await waiter
    finally:
        configure_runtime_wakeup(None)
        await hint.aclose()


def _wakeup_metric_count(text: str, *, topic: str, event: str) -> float:
    total = 0.0
    for line in text.splitlines():
        if not line.startswith("runtime_wakeup_hint_total{"):
            continue
        if f'topic="{topic}"' not in line or f'event="{event}"' not in line:
            continue
        total += float(line.rsplit(" ", 1)[1])
    return total


async def test_runtime_wakeup_hint_records_topic_delivery_and_timeout() -> None:
    hint = RuntimeWakeupHint()
    try:
        before = render_metrics()
        waiter = asyncio.create_task(hint.wait(2, topic="memory"))
        await asyncio.sleep(0)
        await hint.notify("memory")
        await asyncio.wait_for(waiter, timeout=1)
        await hint.wait(0.01, topic="delivery")
        after = render_metrics()
        assert _wakeup_metric_count(after, topic="memory", event="notify") >= (
            _wakeup_metric_count(before, topic="memory", event="notify") + 1
        )
        assert _wakeup_metric_count(after, topic="memory", event="woken") >= (
            _wakeup_metric_count(before, topic="memory", event="woken") + 1
        )
        assert _wakeup_metric_count(after, topic="delivery", event="timeout") >= (
            _wakeup_metric_count(before, topic="delivery", event="timeout") + 1
        )
    finally:
        await hint.aclose()


async def test_memory_supervisor_maintenance_cadence_ignores_hint_count(monkeypatch) -> None:
    hint = RuntimeWakeupHint()
    claims = 0
    expires = 0
    confirms = 0

    class _Jobs:
        async def claim(self, instance, *, exclude):
            nonlocal claims
            del instance, exclude
            claims += 1
            return None

    class _Worker:
        jobs = _Jobs()
        factory = object()

    class _Leader:
        async def acquire(self, **_: Any) -> bool:
            return True

        async def renew(self, **_: Any) -> bool:
            return True

        async def release(self, **_: Any) -> bool:
            return True

        async def aclose(self) -> None:
            return None

    async def _expire(factory):
        nonlocal expires
        del factory
        expires += 1

    async def _confirm(factory):
        nonlocal confirms
        del factory
        confirms += 1

    monkeypatch.setattr(supervisor_module, "expire_memories", _expire)
    monkeypatch.setattr(supervisor_module, "expire_confirmations", _confirm)
    supervisor = MemorySupervisor(
        _Worker(),  # type: ignore[arg-type]
        instance_id="runtime-test",
        poll_sec=60,
        leader=_Leader(),  # type: ignore[arg-type]
        wakeup=hint,
    )
    task = asyncio.create_task(supervisor.run_forever())
    try:
        async with asyncio.timeout(2):
            while claims < 1 or expires < 1 or confirms < 1:
                await asyncio.sleep(0.005)
        for _ in range(25):
            hint.wake_local("memory")
            await asyncio.sleep(0.005)
        assert expires == 1 and confirms == 1, "maintenance cadence must not follow hints"
        assert claims >= 20, "memory hints must still wake job claiming promptly"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await supervisor.close()
        await hint.aclose()

