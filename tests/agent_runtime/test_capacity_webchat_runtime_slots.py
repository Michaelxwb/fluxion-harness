"""B-232：[integration] Runtime 执行槽与独立监督（design §3.2 / §4.1）。

真实边界（不 mock 存储或租约）：
- 真实 `ContinuationPump`/`ExecutionSupervisor`/`claim_continuation`/`RunService` 业务路径：
  领取、占槽、片段收尾、续租、回收、控制领取全部走真实代码；
- 隔离 PostgreSQL（空库 + `alembic upgrade head`，跑完即 drop）：会话/冻结快照/`CREATED` Run/
  `OPEN` 提交/事件/租约/工具操作/控制出箱都只落在本次独立库；
- 真实持久等待边界：`try_wait`（WAITING_TOOL，清租约）与 `release_lease_and_wait`
  （WAITING_INPUT）都写真实 PG；
- 真实 PG 行事实驱动心跳/回收/控制：`renew_execution`/`reap_abandoned_runs`/
  `ControlDispatcher.claim`，不替换存储或租约。

关键断言（B-232 契约）：
1. 本地有槽才 PG claim：没有空闲槽时 `claim_and_submit` **不调用** claim（排队行保持
   `CREATED`/无租约）；片段结束释放槽后按同一真实领取路径立即补齐；
2. 无界 gather 替换为有界监督：真实 `ContinuationPump` 的并发片段数恰为槽位数，重复 tick
   不再多领，只有槽位数那么多的 Run 真的被 PG 领取；
3. WAITING_TOOL/WAITING_INPUT 结束片段即释放槽（Run 仍非终态），释放出的槽立刻可用；
4. 心跳/回收/控制不排在长任务队尾：槽全忙时续租、回收、控制各自独立推进；
5. 断流不取消执行：HTTP 侧断开后受监督执行继续持有租约跑完并释放槽；
6. 独立回收：Run 失去归属（Reaper 接管/终态）后，卡死片段由独立监督循环按 PG 事实回收，
   归属仍在时不误回收。
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from muad_agent_core.agent import AgentRunner
from muad_agent_core.agent.continuation import RunnerCheckpoint, WaitDecision
from muad_agent_core.model import OpenAICompatibleProvider
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolRegistry, ToolResult
from muad_agent_runtime.application.async_tools.continuation_pump import ContinuationPump
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionIdentity,
    ExecutionLifecycle,
    LaunchCandidate,
    claim_continuation,
    renew_execution,
    try_wait,
)
from muad_agent_runtime.application.async_tools.control_dispatcher import (
    ControlDispatcher,
    ControlDispatchPolicy,
)
from muad_agent_runtime.application.async_tools.operations import (
    add_cancel_command,
    reserve_operation,
)
from muad_agent_runtime.application.async_tools.supervisor import (
    ClaimedExecution,
    ExecutionSupervisor,
    reclaim_stale_executions,
)
from muad_agent_runtime.application.checkpoint import release_lease_and_wait
from muad_agent_runtime.application.context_settings import resolve_pool_execution_policy
from muad_agent_runtime.application.continuation_execution import continuation_executor
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorEvent,
    ExecutorRequest,
    RunExecutor,
)
from muad_agent_runtime.application.ports import (
    NullPlatformSettingsClient,
    PlatformSettingsSnapshot,
)
from muad_agent_runtime.application.run_resume import transition_human_resume
from muad_agent_runtime.application.run_service import (
    RunService,
    reap_abandoned_runs,
    snapshot_policy,
)
from muad_agent_runtime.application.runtime_wakeup import (
    RuntimeWakeupHint,
    configure_runtime_wakeup,
    runtime_wakeup_hint,
)
from muad_agent_runtime.application.task_client import TaskSubmissionContext
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_config_reader import MemberRef
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RunSubmission,
    RuntimeSnapshot,
)
from muad_contracts import (
    ChannelContext,
    CompletionMode,
    MessageInput,
    ResolvedAgent,
    ResolveDefinitionResponse,
    ResolvedModel,
    ResolvedSkill,
    RunRequest,
    RunStatus,
    SkillExecutionMode,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_runtime.conftest import FakeResolveClient
from agent_runtime.test_clock_and_checkpoint_folding import _capture_sql
from tests.async_tool_slots import occupy_slot
from tests.async_tool_submissions import EMPTY_STDIN_CONTRACT

ENTRY_ID = uuid.uuid4()

pytestmark = pytest.mark.integration

INSTANCE = "runtime-slots-b232"
WAIT_TIMEOUT_SEC = 15.0
TERMINAL_STATUSES = ("COMPLETED", "FAILED", "CANCELLED")


# --------------------------------------------------------------------------- #
# 隔离数据存储：本任务边界
# --------------------------------------------------------------------------- #


@pytest.fixture
async def isolated_runtime(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """隔离 PostgreSQL/Redis 号位 + Runtime 进程环境；跑完 drop，不触碰共享 dev 库。"""
    monkeypatch.setenv("DATABASE_URL", async_tool_datastore["database_url"])
    monkeypatch.setenv("REDIS_URL", async_tool_datastore["redis_url"])
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("CONSOLE_PLATFORM_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "slots-internal-token")
    await runtime_db.dispose_engine()
    try:
        yield get_session_factory()
    finally:
        # 退出时清缓存：后续套件按已还原的环境重建 engine，不指向已 drop 的库。
        await runtime_db.dispose_engine()


# --------------------------------------------------------------------------- #
# 真实来源：会话 + 冻结快照 + CREATED Run + OPEN 提交（领取谓词要求的全部事实）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _SeededRun:
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    tenant_id: str
    user_id: uuid.UUID
    agent_id: uuid.UUID
    skill: ResolvedSkill | None


@dataclass(frozen=True, slots=True)
class _RunState:
    status: str
    lease_owner: str | None
    lease_until: datetime | None
    execution_epoch: int
    error_code: str | None = None


def _async_skill() -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="async",
        name="Async",
        description="",
        version="1",
        checksum="sha256:" + "a" * 64,
        storage_key="skills/async.zip",
        execution_mode=SkillExecutionMode.ASYNC,
        frontmatter={"invocation_contract": EMPTY_STDIN_CONTRACT},
        source="ADMIN",
        risk_level="normal",
    )


async def _seed_claimable_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    with_skill: bool = False,
    model_base_url: str = "http://model.invalid/v1",
    deadline_seconds: int = 600,
) -> _SeededRun:
    tenant_id, user_id, agent_id = f"slots-{uuid.uuid4().hex[:12]}", uuid.uuid4(), uuid.uuid4()
    skill = _async_skill() if with_skill else None
    agent = ResolvedAgent(id=agent_id, key="slots-agent", revision=1, instructions="", runtime_config={})
    model = ResolvedModel(id=uuid.uuid4(), revision=1, model_id="probe", base_url=model_base_url, params={})
    run_id = uuid.uuid4()
    async with factory() as session, session.begin():
        conversation = Conversation(tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
        session.add(conversation)
        await session.flush()
        snapshot = RuntimeSnapshot(
            tenant_id=tenant_id,
            agent_revision=agent.revision,
            model_revision=model.revision,
            agent_json=agent.model_dump(mode="json"),
            model_json=model.model_dump(mode="json", exclude={"api_key"}),
            skill_catalog_json=[skill.model_dump(mode="json")] if skill else [],
            mcp_catalog_json=[],
            policy_json=snapshot_policy(),
            prompt_template_version="1",
            schema_version=1,
            content_hash="sha256:" + "b" * 64,
        )
        session.add(snapshot)
        await session.flush()
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=tenant_id,
                conversation_id=conversation.id,
                user_id=user_id,
                agent_id=agent_id,
                snapshot_id=snapshot.id,
                status=RunStatus.CREATED,
                input_text="slots",
                trace_id="slots-b232",
                deadline_at=datetime.now(UTC) + timedelta(seconds=deadline_seconds),
            )
        )
        session.add(
            RunSubmission(
                tenant_id=tenant_id,
                run_id=run_id,
                conversation_id=conversation.id,
                idempotency_key=uuid.uuid4().hex,
                endpoint="create-run",
                request_fingerprint="sha256:" + "c" * 64,
                actor_user_id=user_id,
            )
        )
        await session.flush()
        conversation_id = conversation.id
    return _SeededRun(run_id, conversation_id, tenant_id, user_id, agent_id, skill)


async def _run_state(factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> _RunState:
    async with factory() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None, f"run {run_id} must exist"
        return _RunState(
            str(row.status), row.lease_owner, row.lease_until, int(row.execution_epoch), row.error_code
        )


async def _leased_by(
    factory: async_sessionmaker[AsyncSession], seeded: list[_SeededRun], owner: str
) -> set[uuid.UUID]:
    async with factory() as session:
        rows = await session.scalars(
            sa.select(RunRecord.id).where(
                RunRecord.id.in_([item.run_id for item in seeded]),
                RunRecord.status == RunStatus.RUNNING,
                RunRecord.lease_owner == owner,
            )
        )
        return set(rows)


async def _wait_until(
    predicate: Callable[[], bool], *, timeout: float = WAIT_TIMEOUT_SEC
) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def _wait_state(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    predicate: Callable[[_RunState], bool],
    *,
    timeout: float = WAIT_TIMEOUT_SEC,
) -> _RunState:
    last: _RunState | None = None
    try:
        async with asyncio.timeout(timeout):
            while True:
                last = await _run_state(factory, run_id)
                if predicate(last):
                    return last
                await asyncio.sleep(0.05)
    except TimeoutError as exc:
        raise AssertionError(f"run {run_id} never matched; last state={last}") from exc


def _resolve_response(agent_id: uuid.UUID) -> ResolveDefinitionResponse:
    return ResolveDefinitionResponse(
        agent=ResolvedAgent(
            id=agent_id, key="slots-agent", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(), revision=1, model_id="probe", base_url="http://model.invalid/v1", params={}
        ),
        skills=[],
        mcp_servers=[],
    )


def _context(seeded: _SeededRun, model: ResolvedModel | None = None) -> TaskSubmissionContext:
    assert seeded.skill is not None, "context needs a frozen skill"
    return TaskSubmissionContext(
        tenant_id=seeded.tenant_id,
        actor_user_id=seeded.user_id,
        agent=ResolvedAgent(
            id=seeded.agent_id, key="slots-agent", revision=1, instructions="", runtime_config={}
        ),
        model=model
        or ResolvedModel(
            id=uuid.uuid4(), revision=1, model_id="probe", base_url="http://model.invalid/v1", params={}
        ),
        skills=(seeded.skill,),
        source_run_id=seeded.run_id,
    )


# --------------------------------------------------------------------------- #
# 占槽片段与领取包装：制造长任务/卡死片段，不替换存储或租约
# --------------------------------------------------------------------------- #


class _BlockedSegments:
    """占槽到显式放行：单槽「卡死」只占自己的槽，放行/取消才结束片段。"""

    def __init__(self) -> None:
        self._gates: dict[uuid.UUID, asyncio.Event] = {}

    def register(self, run_id: uuid.UUID) -> None:
        """领取即登记（领取是同步事实，片段任务随后才被调度）。"""
        self._gates.setdefault(run_id, asyncio.Event())

    def _gate(self, run_id: uuid.UUID) -> asyncio.Event:
        self.register(run_id)
        return self._gates[run_id]

    async def __call__(self, run: RunRecord) -> None:
        await self._gate(run.id).wait()

    def release(self, run_id: uuid.UUID) -> None:
        self._gate(run_id).set()

    def release_all(self) -> None:
        for gate in self._gates.values():
            gate.set()

    def occupied(self) -> tuple[uuid.UUID, ...]:
        return tuple(self._gates)


class _CountingClaim:
    """真实 `claim_continuation` 的计数包装：证明「没有本地槽就没有 PG 领取」。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        instance_id: str,
        segments: _BlockedSegments,
        *,
        lease_sec: int = 60,
    ) -> None:
        self.factory, self.instance, self.segments = factory, instance_id, segments
        self.lease_sec = lease_sec
        self.calls: list[frozenset[uuid.UUID]] = []

    async def __call__(
        self, excluded: frozenset[uuid.UUID]
    ) -> ClaimedExecution | None:
        self.calls.append(excluded)
        run = await claim_continuation(
            self.factory, instance_id=self.instance, lease_sec=self.lease_sec, exclude_runs=excluded
        )
        if run is None:
            return None
        self.segments.register(run.id)
        return ClaimedExecution(run.id, run.execution_epoch, partial(self.segments, run))


class _WaitBoundaryExecution:
    """真实持久等待边界后结束片段：WAITING_TOOL 走 `try_wait`，WAITING_INPUT 走租约释放。"""

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], seeded: _SeededRun, boundary: str
    ) -> None:
        self.factory, self.seeded, self.boundary = factory, seeded, boundary

    async def __call__(self, run: RunRecord) -> None:
        if self.boundary == "WAITING_TOOL":
            await reserve_operation(
                self.factory,
                _context(self.seeded),
                skill=_context(self.seeded).skills[0],
                input_data={},
                call_id="call-1",
                completion_mode=CompletionMode.JOIN,
            )
            decision = await try_wait(
                self.factory,
                ExecutionIdentity.of(run),
                RunnerCheckpoint(turns=1),
                assistant_text="working",
            )
            assert decision == WaitDecision.WAIT
            return
        async with self.factory() as session, session.begin():
            await release_lease_and_wait(
                session, run_id=run.id, conversation_id=run.conversation_id
            )


# --------------------------------------------------------------------------- #
# 1. 本地有槽才 PG claim
# --------------------------------------------------------------------------- #


async def test_b232_local_slot_gates_pg_claim_and_reclaims_on_segment_end(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    factory = isolated_runtime
    seeded = [await _seed_claimable_run(factory) for _ in range(3)]
    supervisor = ExecutionSupervisor(max_concurrency=2)
    segments = _BlockedSegments()
    claim = _CountingClaim(factory, INSTANCE, segments)
    full = asyncio.Event()
    try:
        assert await supervisor.claim_and_submit(claim) is True
        assert await supervisor.claim_and_submit(claim, on_full=full.set) is True
        assert not full.is_set()
        leased = await _leased_by(factory, seeded, INSTANCE)
        assert len(leased) == 2 and supervisor.execution_count == 2
        assert supervisor.slot_limit == 2 and supervisor.free_slots == 0
        calls_before = len(claim.calls)
        # 槽已满：第三次领取不得触碰 PG（claim 一次都不调用），排队行保持 CREATED/无租约
        assert await supervisor.claim_and_submit(claim, on_full=full.set) is False
        assert full.is_set()
        assert len(claim.calls) == calls_before, "没有本地槽时不得发起 PG 领取"
        queued = next(item.run_id for item in seeded if item.run_id not in leased)
        state = await _run_state(factory, queued)
        assert (state.status, state.lease_owner, state.execution_epoch) == ("CREATED", None, 0)
        # 片段结束即释放槽（Run 仍非终态）：同一真实领取路径立即补齐
        segments.release(next(iter(leased)))
        await _wait_until(lambda: supervisor.execution_count == 1)
        assert (await _run_state(factory, next(iter(leased)))).status == "RUNNING"
        assert await supervisor.claim_and_submit(claim) is True
        assert (await _run_state(factory, queued)).lease_owner == INSTANCE
        assert supervisor.execution_count == 2
    finally:
        segments.release_all()
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 2. 无界 gather 替换为有界监督
# --------------------------------------------------------------------------- #


async def test_b232_pump_bounds_concurrency_to_local_slots(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    factory = isolated_runtime
    seeded = [await _seed_claimable_run(factory) for _ in range(4)]
    supervisor = ExecutionSupervisor(max_concurrency=2)
    segments = _BlockedSegments()
    pump = ContinuationPump(
        factory, supervisor, segments, instance_id=INSTANCE, lease_sec=60, poll_sec=0.05
    )
    try:
        assert await pump.run_once() == 2
        assert supervisor.execution_count == 2
        # 有界：重复 tick 不再多领，PG 里只有两个槽位的 Run 真的被领取
        assert await pump.run_once() == 0
        assert supervisor.execution_count == 2
        leased = await _leased_by(factory, seeded, INSTANCE)
        assert len(leased) == 2
        queued = next(item.run_id for item in seeded if item.run_id not in leased)
        assert (await _run_state(factory, queued)).lease_owner is None
        # 片段结束（Run 仍非终态）⇒ 槽释放，pump 下一轮补齐
        segments.release(next(iter(leased)))
        await _wait_until(lambda: supervisor.execution_count == 1)
        assert await pump.run_once() == 1
        assert (await _run_state(factory, queued)).lease_owner == INSTANCE
        assert supervisor.execution_count == 2
    finally:
        segments.release_all()
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 3. WAITING_TOOL/WAITING_INPUT 结束片段即释放槽
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("boundary", ["WAITING_TOOL", "WAITING_INPUT"])
async def test_b232_wait_boundary_releases_segment_slot(
    isolated_runtime: async_sessionmaker[AsyncSession], boundary: str
) -> None:
    factory = isolated_runtime
    waiting = await _seed_claimable_run(factory, with_skill=True)
    queued = await _seed_claimable_run(factory)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    pump = ContinuationPump(
        factory,
        supervisor,
        _WaitBoundaryExecution(factory, waiting, boundary),
        instance_id=INSTANCE,
        lease_sec=60,
        poll_sec=0.05,
    )
    try:
        assert await pump.run_once() == 1
        state = await _wait_state(factory, waiting.run_id, lambda item: item.status == boundary)
        assert state.status not in TERMINAL_STATUSES
        assert state.lease_owner is None, "持久等待边界释放执行租约"
        # 片段槽已释放（与 Run 终态解耦），排队中的另一条 Run 立即被真实领取
        await _wait_until(lambda: supervisor.execution_count == 0)
        assert await pump.run_once() == 1
        assert (await _run_state(factory, queued.run_id)).lease_owner == INSTANCE
    finally:
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 4. 心跳/回收/控制不排在长任务队尾
# --------------------------------------------------------------------------- #


async def test_b232_heartbeat_reclaim_and_control_progress_while_slots_busy(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    factory = isolated_runtime
    busy_source = await _seed_claimable_run(factory, with_skill=True)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    segments = _BlockedSegments()
    claim = _CountingClaim(factory, INSTANCE, segments)
    assert await supervisor.claim_and_submit(claim) is True
    busy = next(iter(segments.occupied()))
    assert busy == busy_source.run_id, "唯一可领取来源先占槽"
    # 另一条来源在占槽之后种入：用于真实回收路径，不参与本次领取竞争
    stale = await _seed_claimable_run(factory)
    async with factory() as session, session.begin():
        row = await session.get(RunRecord, stale.run_id)
        assert row is not None
        row.status, row.lease_owner, row.execution_epoch = RunStatus.RUNNING, "abandoned", 1
        row.lease_until = datetime.now(UTC) - timedelta(seconds=5)
    client = httpx.AsyncClient(trust_env=False)
    try:
        async with asyncio.timeout(WAIT_TIMEOUT_SEC):
            # 心跳：槽全忙时对占槽 Run 的真实续租仍然推进
            before = (await _run_state(factory, busy)).lease_until
            assert before is not None
            identity = ExecutionIdentity(busy_source.tenant_id, busy, INSTANCE, 1)
            assert await renew_execution(factory, identity, lease_sec=60) is True
            after = (await _run_state(factory, busy)).lease_until
            assert after is not None and after > before
            # 回收：另一条租约过期的 RUNNING Run 被真实 Reaper 接管
            assert await reap_abandoned_runs(factory) >= 1
            reaped = await _run_state(factory, stale.run_id)
            assert (reaped.status, reaped.lease_owner) == ("FAILED", None)
            # 控制：占槽 Run 的真实工具操作 + 取消命令仍被独立领取
            context = _context(busy_source)
            op = await reserve_operation(
                factory,
                context,
                skill=context.skills[0],
                input_data={},
                call_id="control-1",
                completion_mode=CompletionMode.JOIN,
            )
            async with factory() as session, session.begin():
                await add_cancel_command(session, op, datetime.now(UTC))
            dispatcher = ControlDispatcher(
                factory,
                client,
                "http://127.0.0.1:9",
                policy=ControlDispatchPolicy(poll_sec=0.05),
                instance_id=INSTANCE,
            )
            rows = await dispatcher.claim(datetime.now(UTC), operation_id=op.id)
            commands = {str(row.command) for row in rows}
            assert rows and all(row.operation_id == op.id for row in rows)
            assert "CANCEL_OPERATION" in commands, "控制命令在槽全忙时仍被独立领取"
        assert supervisor.execution_count == 1, "独立路径不抢占也不释放占槽片段"
    finally:
        await client.aclose()
        segments.release_all()
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 5. 断流不取消执行
# --------------------------------------------------------------------------- #


def _run_request(
    *, agent_id: uuid.UUID, user_id: uuid.UUID, conversation_id: uuid.UUID | None
) -> RunRequest:
    return RunRequest(
        agent_id=agent_id,
        platform_user_id=user_id,
        conversation_id=conversation_id,
        channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-slots"),
        message=MessageInput(id=f"msg-{uuid.uuid4()}", text="keep running"),
    )


async def test_full_launch_wakes_idle_pump_for_next_free_slot(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    sleeping, release = asyncio.Event(), asyncio.Event()

    class ObservedHint(RuntimeWakeupHint):
        async def wait(self, timeout: float, *, topic: str) -> None:
            sleeping.set()
            await super().wait(timeout, topic=topic)

    previous, hint = runtime_wakeup_hint(), ObservedHint()
    supervisor = ExecutionSupervisor(max_concurrency=1)
    segments = _BlockedSegments()
    pump = ContinuationPump(
        isolated_runtime, supervisor, segments, instance_id=INSTANCE, lease_sec=60, poll_sec=60, wakeup=hint
    )
    agent_id = uuid.uuid4()
    request = _run_request(agent_id=agent_id, user_id=uuid.uuid4(), conversation_id=None)
    configure_runtime_wakeup(hint)
    task = asyncio.create_task(pump.run_forever())
    try:
        # 空扫已结束。先占满槽，再提交新 Run，不能靠轮询或一次无关的唤醒补位。
        await asyncio.wait_for(sleeping.wait(), timeout=5)
        assert await occupy_slot(supervisor, uuid.uuid4(), release.wait)
        async with isolated_runtime() as session:
            service = RunService(
                session, FakeResolveClient(response=_resolve_response(agent_id)), INSTANCE,
                NullPlatformSettingsClient(), supervisor=supervisor,
            )
            started = await service.start(request, f"slots-{uuid.uuid4().hex[:12]}")
        await _wait_until(lambda: hint.generation("continuation") > 0, timeout=3)
        queued = await _run_state(isolated_runtime, started.run_id)
        assert (queued.status, queued.lease_owner, queued.execution_epoch) == ("CREATED", None, 0)
        release.set()
        await _wait_until(lambda: segments.occupied() == (started.run_id,), timeout=5)
        claimed = await _run_state(isolated_runtime, started.run_id)
        assert (claimed.status, claimed.lease_owner, claimed.execution_epoch) == ("RUNNING", INSTANCE, 1)
        assert hint.generation("continuation") == 1
    finally:
        configure_runtime_wakeup(previous)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await supervisor.close()
        await hint.aclose()


async def test_b232_disconnected_stream_keeps_supervised_execution_running(
    isolated_runtime: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = isolated_runtime
    monkeypatch.setenv("RUN_HEARTBEAT_SEC", "1")
    tenant_id, agent_id, user_id = f"slots-{uuid.uuid4().hex[:12]}", uuid.uuid4(), uuid.uuid4()
    supervisor = ExecutionSupervisor(max_concurrency=1)
    gate = asyncio.Event()

    class _GatedExecutor:
        async def run(self) -> AsyncIterator[ExecutorEvent]:
            yield ExecutorEvent(type="message.delta", data={"delta": "started"})
            await gate.wait()
            yield ExecutorEvent(type="message.delta", data={"delta": "done"})

    async def _gated_factory(request: ExecutorRequest) -> RunExecutor:
        return _GatedExecutor()

    resolve = FakeResolveClient(response=_resolve_response(agent_id))
    try:
        async with factory() as session:
            service = RunService(
                session,
                resolve,
                INSTANCE,
                NullPlatformSettingsClient(),
                executor_factory=_gated_factory,
                supervisor=supervisor,
            )
            started = await service.start(
                _run_request(agent_id=agent_id, user_id=user_id, conversation_id=None), tenant_id
            )
            iterator = started.events
            first = await anext(iterator)
            assert first.type == "run.created"
            await iterator.aclose()  # HTTP 侧断开
        # 领取/消费在后台任务里启动：等监督器接管后，断流仍不取消执行
        async with asyncio.timeout(15):
            while supervisor.execution_count == 0:
                await asyncio.sleep(0.01)
        # 断流后：受监督执行仍在自己的槽里跑，Run 未取消
        assert supervisor.execution_count == 1
        state = await _run_state(factory, started.run_id)
        assert state.status == "RUNNING" and state.lease_owner == INSTANCE
        # 片段内心跳继续推进租约（执行不依赖订阅方存活）
        before = state.lease_until
        assert before is not None
        renewed = await _wait_state(
            factory, started.run_id, lambda item: bool(item.lease_until and item.lease_until > before)
        )
        assert renewed.lease_owner == INSTANCE
        gate.set()
        await _wait_until(lambda: supervisor.execution_count == 0)
        final = await _run_state(factory, started.run_id)
        assert (final.status, final.lease_owner) == ("COMPLETED", None)
    finally:
        gate.set()
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 6. 独立回收：卡死槽按 PG 归属事实回收，归属仍在时不误回收
# --------------------------------------------------------------------------- #


async def test_b232_stuck_slot_is_reclaimed_after_ownership_is_lost(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    factory = isolated_runtime
    stuck_source = await _seed_claimable_run(factory)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    segments = _BlockedSegments()
    claim = _CountingClaim(factory, INSTANCE, segments)

    try:
        assert await supervisor.claim_and_submit(claim) is True
        stuck = next(iter(segments.occupied()))
        assert stuck == stuck_source.run_id, "唯一可领取来源先占槽"
        # 另一条来源在占槽之后种入：用于释放出的槽立即可复用
        other = await _seed_claimable_run(factory)
        # 归属仍在：监督循环不得误回收
        assert await reclaim_stale_executions(factory, supervisor, instance_id=INSTANCE) == 0
        assert supervisor.execution_count == 1
        # 真实回收路径让 Run 失去归属（租约过期 ⇒ Reaper 接管为 FAILED）
        async with factory() as session, session.begin():
            row = await session.get(RunRecord, stuck)
            assert row is not None
            row.lease_until = datetime.now(UTC) - timedelta(seconds=5)
        assert await reap_abandoned_runs(factory) >= 1
        assert (await _run_state(factory, stuck)).status == "FAILED"
        # 槽仍被卡死片段占着（槽释放与 Run 终态解耦）：独立监督按 PG 事实回收它
        assert supervisor.execution_count == 1
        assert await reclaim_stale_executions(factory, supervisor, instance_id=INSTANCE) == 1
        await _wait_until(lambda: supervisor.execution_count == 0)
        # 释放出的槽立即可用：真实领取路径补齐
        assert await supervisor.claim_and_submit(claim) is True
        assert (await _run_state(factory, other.run_id)).lease_owner == INSTANCE
    finally:
        segments.release_all()
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 7. main.py 装配：槽位预算注入 + 独立监督循环
# --------------------------------------------------------------------------- #


async def test_b232_lifespan_injects_slot_budget_and_runs_slot_supervision(
    isolated_runtime: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUNTIME_EXECUTION_CONCURRENCY", "3")
    monkeypatch.setenv("RUN_REAPER_INTERVAL_SEC", "1")
    from muad_agent_runtime import main

    gate = asyncio.Event()
    async with main.lifespan(main.app):
        supervisor = main.app.state.execution_supervisor
        assert isinstance(supervisor, ExecutionSupervisor)
        assert supervisor.slot_limit == 3, "启动配置注入执行槽预算"
        slot_task = main.app.state.execution_slot_task
        assert not slot_task.done()
        # 独立监督循环按 PG 归属事实回收：没有对应 Run 行的片段不属于本实例
        assert await occupy_slot(supervisor, uuid.uuid4(), gate.wait) is True
        assert supervisor.execution_count == 1
        await _wait_until(lambda: supervisor.execution_count == 0)
    assert slot_task.done()


# --------------------------------------------------------------------------- #
# 8. 有界槽的边界：非法预算与同一 Run 不重复占槽
# --------------------------------------------------------------------------- #


def test_b232_supervisor_rejects_invalid_slot_budget() -> None:
    for invalid in (0, 257, True):
        with pytest.raises(ValueError):
            ExecutionSupervisor(max_concurrency=invalid)  # type: ignore[arg-type]


async def test_b232_supervisor_never_double_books_a_run_slot() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=1)
    gate = asyncio.Event()
    run_id = uuid.uuid4()
    try:
        assert await occupy_slot(supervisor, run_id, gate.wait) is True
        assert await occupy_slot(supervisor, run_id, gate.wait) is False, "同一 Run 不重复占槽"
        assert await occupy_slot(supervisor, uuid.uuid4(), gate.wait) is False, "无空闲槽不接收"
        assert supervisor.execution_count == 1 and supervisor.free_slots == 0
    finally:
        gate.set()
        await _wait_until(lambda: supervisor.execution_count == 0)
        await supervisor.close()


@pytest.mark.parametrize("demand", [1, 2])
async def test_pressure_only_wakes_one_slot_per_distinct_queued_run(demand: int) -> None:
    supervisor = ExecutionSupervisor(max_concurrency=4)
    active = [uuid.uuid4() for _ in range(4)]
    queued = [uuid.uuid4() for _ in range(demand)]
    work = asyncio.create_task(asyncio.Event().wait())
    yielded: list[uuid.UUID] = []

    async def segment(run_id: uuid.UUID) -> None:
        await supervisor.wait_for_pressure(
            run_id, work, deadline=asyncio.get_running_loop().time() + 10, can_yield=lambda: True,
        )
        yielded.append(run_id)
        await asyncio.Event().wait()

    try:
        for run_id in active:
            assert await occupy_slot(supervisor, run_id, partial(segment, run_id))
        if demand == 1:
            # 后来才遇到排队，已进入内联等待的 Skill 也能及时响应。
            await _wait_until(lambda: len(supervisor._waiters) == len(active))
        supervisor.note_queued(active[0], ttl_sec=10)
        for run_id in queued:
            supervisor.note_queued(run_id, ttl_sec=10)
            supervisor.note_queued(run_id, ttl_sec=10)
        await _wait_until(lambda: len(yielded) == demand)
        assert yielded == active[:demand]
        assert supervisor.free_slots == 0 and not work.done()
        # 片段真正结束后才释放槽，后提交的候选可以先领取。
        for run_id, candidate in zip(yielded, reversed(queued), strict=True):
            slot = next(slot for slot in supervisor.active_slots() if slot.run_id == run_id)
            assert supervisor.reclaim(slot)
            await supervisor.wait_for_slot()
            assert await occupy_slot(supervisor, candidate, asyncio.Event().wait)
        assert not supervisor._queued and not supervisor._yielding
        assert len(yielded) == demand
    finally:
        await supervisor.close()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
    assert not supervisor._waiters and not supervisor._queued


async def test_pressure_rechecks_completion_and_human_reservation_before_yielding() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=3)
    active = [uuid.uuid4() for _ in range(3)]
    work = [asyncio.create_task(asyncio.Event().wait()) for _ in active]
    yielded = asyncio.Event()

    async def segment(index: int) -> None:
        await supervisor.wait_for_pressure(
            active[index], work[index], deadline=asyncio.get_running_loop().time() + 10,
            can_yield=lambda: index != 1,
        )
        if not work[index].done():
            assert index == 2
            yielded.set()
        await asyncio.Event().wait()

    try:
        for index, run_id in enumerate(active):
            assert await occupy_slot(supervisor, run_id, partial(segment, index))
        await _wait_until(lambda: len(supervisor._waiters) == len(active))
        supervisor.note_queued(uuid.uuid4(), ttl_sec=10)
        work[0].cancel()
        await asyncio.wait_for(yielded.wait(), timeout=2)
        assert supervisor._yielding == {active[2]}
    finally:
        await supervisor.close()
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
    assert not supervisor._yielding and not supervisor._queued and not supervisor._waiters


@pytest.mark.parametrize("outcome", ["claimed", "empty", "failed"])
async def test_in_flight_claim_cannot_trigger_premature_handoff(outcome: str) -> None:
    supervisor = ExecutionSupervisor(max_concurrency=2)
    active, queued = uuid.uuid4(), uuid.uuid4()
    work = asyncio.create_task(asyncio.Event().wait())
    end = asyncio.Event()

    async def segment() -> None:
        await supervisor.wait_for_pressure(
            active, work, deadline=asyncio.get_running_loop().time() + 10, can_yield=lambda: True,
        )
        end.set()

    async def claim(
        _excluded: frozenset[uuid.UUID],
    ) -> ClaimedExecution | None:
        supervisor.note_queued(queued, ttl_sec=10)
        assert queued in supervisor._queued
        assert not supervisor._waiters[active].done()
        if outcome == "failed":
            raise RuntimeError("claim failed")
        return ClaimedExecution(queued, 1, asyncio.Event().wait) if outcome == "claimed" else None

    try:
        assert await occupy_slot(supervisor, active, segment)
        await _wait_until(lambda: active in supervisor._waiters)
        supervisor.note_queued(queued, ttl_sec=10)
        assert not supervisor._queued
        if outcome == "failed":
            with pytest.raises(RuntimeError, match="claim failed"):
                await supervisor.claim_and_submit(claim)
        else:
            assert await supervisor.claim_and_submit(claim) == (outcome == "claimed")
        assert not supervisor._queued and not end.is_set()
    finally:
        await supervisor.close()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_local_pressure_expires_and_clears_when_ordinary_slot_frees() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=1)
    release = asyncio.Event()
    try:
        assert await occupy_slot(supervisor, uuid.uuid4(), release.wait)
        supervisor.note_queued(uuid.uuid4(), ttl_sec=0.01)
        supervisor.note_queued(uuid.uuid4(), ttl_sec=10)
        assert len(supervisor._queued) == supervisor.slot_limit
        await _wait_until(lambda: not supervisor._queued)
        supervisor.note_queued(uuid.uuid4(), ttl_sec=10)
        release.set()
        await asyncio.wait_for(supervisor.wait_for_slot(), timeout=2)
        assert not supervisor._queued
    finally:
        await supervisor.close()


async def test_supervisor_propagates_claim_failure_and_releases_pending_slot() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=1)
    failure = RuntimeError("claim failed")

    async def claim(_excluded: frozenset[uuid.UUID]) -> None:
        raise failure

    try:
        with pytest.raises(RuntimeError) as raised:
            await supervisor.claim_and_submit(claim)
        assert raised.value is failure
        assert supervisor.free_slots == 1
        assert await occupy_slot(supervisor, uuid.uuid4(), asyncio.Event().wait)
    finally:
        await supervisor.close()


async def test_supervisor_propagates_cancel_during_claim_and_releases_pending_slot() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=1)
    entered = asyncio.Event()

    async def claim(_excluded: frozenset[uuid.UUID]) -> None:
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(supervisor.claim_and_submit(claim))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert supervisor.free_slots == 1
        assert await occupy_slot(supervisor, uuid.uuid4(), asyncio.Event().wait)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await supervisor.close()


async def test_supervisor_counts_pending_claims_without_serializing_their_io() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=2)
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    full = asyncio.Event()
    calls = 0

    async def claim(_excluded: frozenset[uuid.UUID]) -> None:
        nonlocal calls
        index = calls
        calls += 1
        entered[index].set()
        await release.wait()

    tasks: list[asyncio.Task[bool]] = []
    try:
        for event in entered:
            tasks.append(asyncio.create_task(supervisor.claim_and_submit(claim, on_full=full.set)))
            await asyncio.wait_for(event.wait(), timeout=1)
        assert supervisor.free_slots == 0
        assert supervisor.execution_count == 0
        assert not full.is_set()
        assert await supervisor.claim_and_submit(claim, on_full=full.set) is False
        assert full.is_set()
        full.clear()
        assert await occupy_slot(supervisor, uuid.uuid4(), asyncio.Event().wait) is False
        assert calls == 2
        release.set()
        assert await asyncio.gather(*tasks) == [False, False]
        assert supervisor.free_slots == 2
        assert not full.is_set()
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await supervisor.close()
    assert not await supervisor.claim_and_submit(claim, on_full=full.set)
    assert not full.is_set()


# --------------------------------------------------------------------------- #
# 真实 HTTP 模型探针（供需要真实模型回合的边界使用）
# --------------------------------------------------------------------------- #


def _probe_app(requests: list[dict[str, Any]]) -> FastAPI:
    """真实模型探针：第 1 回合返回工具调用，第 2 回合返回正文收尾。"""
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def completion(request: Request) -> Any:
        body = await request.json()
        requests.append(body)
        first = len(requests) == 1
        if body.get("stream"):

            async def chunks() -> AsyncIterator[str]:
                if first:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-1",
                                "type": "function",
                                "function": {"name": "execute_skill", "arguments": "{}"},
                            }
                        ]
                    }
                    finish = "tool_calls"
                else:
                    delta, finish = {"content": "probe final"}, "stop"
                yield f'data: {{"choices":[{{"delta": {_json(delta)}}}]}}\n\n'
                yield f'data: {{"choices":[{{"delta": {{}}, "finish_reason": "{finish}"}}]}}\n\n'
                yield "data: [DONE]\n\n"

            return StreamingResponse(chunks(), media_type="text/event-stream")
        message: dict[str, Any] = {"role": "assistant", "content": "" if first else "probe final"}
        if first:
            message["tool_calls"] = [
                {"id": "call-1", "type": "function", "function": {"name": "execute_skill", "arguments": "{}"}}
            ]
        return JSONResponse(
            {
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls" if first else "stop",
                        "message": message,
                    }
                ]
            }
        )

    return app


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value)


@pytest.fixture
async def model_probe() -> AsyncIterator[tuple[list[dict[str, Any]], str]]:
    requests: list[dict[str, Any]] = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = uvicorn.Server(uvicorn.Config(_probe_app(requests), log_level="error", lifespan="off"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        yield requests, f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        listener.close()


# --------------------------------------------------------------------------- #
# 9. 真实模型回合（真实 HTTP 探针）在工具等待处结束片段并释放槽
# --------------------------------------------------------------------------- #


async def test_b232_real_model_round_releases_slot_at_tool_wait(
    isolated_runtime: async_sessionmaker[AsyncSession],
    model_probe: tuple[list[dict[str, Any]], str],
) -> None:
    requests, probe_url = model_probe
    factory = isolated_runtime
    source = await _seed_claimable_run(factory, with_skill=True, model_base_url=f"{probe_url}/v1")
    assert source.skill is not None
    registry = ToolRegistry()

    async def submit(arguments: dict[str, Any], *, call: ToolCall) -> ToolResult:
        op = await reserve_operation(
            factory,
            _context(source),
            skill=source.skill,
            input_data={},
            call_id=call.call_id,
            completion_mode=CompletionMode.JOIN,
        )
        return json.dumps(
            {"operation_id": str(op.id), "submission_status": "PENDING", "task_id": None}
        )

    registry.register(
        ToolDefinition(
            "execute_skill", "submit", {"type": "object", "properties": {}}, ToolEffect.EXTERNAL, submit
        )
    )

    async def executor_factory(request: ExecutorRequest) -> RunExecutor:
        provider = OpenAICompatibleProvider(
            base_url=request.model.base_url,
            model=request.model.model_id,
            api_key=request.model.api_key or None,
        )
        runner = AgentRunner(provider=provider, registry=registry, runtime_events=request.runtime_events)
        return AgentRunnerExecutor(runner=runner, request=request, close=provider.aclose)

    supervisor = ExecutionSupervisor(max_concurrency=1)
    # 生产装配路径：真实 continuation_executor 读冻结快照并跑真实 runner 回合。
    execute = continuation_executor(
        FakeResolveClient(response=_resolve_response(source.agent_id)),
        None,  # type: ignore[arg-type] —— 无 API-09 客户端：模型密钥取快照（本用例不校验鉴权）
        NullPlatformSettingsClient(),
        supervisor,
        executor_factory,
        instance_id=INSTANCE,
    )
    pump = ContinuationPump(
        factory, supervisor, execute, instance_id=INSTANCE, lease_sec=60, poll_sec=0.05
    )
    try:
        assert await pump.run_once() == 1
        state = await _wait_state(factory, source.run_id, lambda item: item.status == "WAITING_TOOL")
        assert len(requests) == 2, "真实 HTTP 模型探针收到两个回合（工具回合 + 等待判定回合）"
        assert state.status not in TERMINAL_STATUSES and state.lease_owner is None
        await _wait_until(lambda: supervisor.execution_count == 0)
        assert await pump.run_once() == 0, "等待中的 Run 不再占槽、也不被重复领取"
    finally:
        await supervisor.close()


# --------------------------------------------------------------------------- #
# 10. 队列领取（continuation pump）执行的 Run 同样沿用快照冻结的模型池
# --------------------------------------------------------------------------- #


async def test_continuation_keeps_frozen_model_pool_and_members(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    """continuation pump 领取执行的 Run 必须走快照冻结的模型池链路。

    该路径曾漏传 `pool`/`model_members`，executor 静默退回直连 provider：不预占容量、
    不计调度、没有租约。双 Runtime 下表现为「某一轮调用凭空少一条 dispatch/lease」，
    而每个 Run 自身仍是 COMPLETED（S-04/S-12 偶发红的根因）。
    """
    factory = isolated_runtime
    source = await _seed_claimable_run(factory)
    member = MemberRef(deployment_id=uuid.uuid4(), credential_id=uuid.uuid4(), weight=1)
    async with factory() as session, session.begin():
        run = await session.get(RunRecord, source.run_id)
        assert run is not None and run.snapshot_id is not None
        snapshot = (
            await session.scalars(
                sa.select(RuntimeSnapshot).where(RuntimeSnapshot.id == run.snapshot_id)
            )
        ).one()
        snapshot.policy_json = snapshot_policy(
            pool=resolve_pool_execution_policy(None), members=(member,)
        )

    captured: list[ExecutorRequest] = []
    finished = asyncio.Event()

    class _NoopExecutor:
        async def run(self) -> AsyncIterator[ExecutorEvent]:
            finished.set()
            if False:  # pragma: no cover - 保持 async generator 形状
                yield ExecutorEvent(type="noop", data={})

    async def executor_factory(request: ExecutorRequest) -> RunExecutor:
        captured.append(request)
        return _NoopExecutor()

    class _Credentials:
        async def resolve_credentials(self, **_: Any) -> dict[str, Any]:
            return {"model": {"api_key": "sk-continuation"}, "mcp_servers": []}

    supervisor = ExecutionSupervisor(max_concurrency=1)
    execute = continuation_executor(
        FakeResolveClient(response=_resolve_response(source.agent_id)),
        _Credentials(),  # type: ignore[arg-type] - 只实现本路径用到的 API-09 方法
        NullPlatformSettingsClient(),
        supervisor,
        executor_factory,
        instance_id=INSTANCE,
    )
    pump = ContinuationPump(
        factory, supervisor, execute, instance_id=INSTANCE, lease_sec=60, poll_sec=0.05
    )
    try:
        assert await pump.run_once() == 1
        async with asyncio.timeout(WAIT_TIMEOUT_SEC):
            await finished.wait()
        await _wait_until(lambda: supervisor.execution_count == 0)
    finally:
        await supervisor.close()

    assert len(captured) == 1, captured
    request = captured[0]
    assert request.pool is not None, "队列领取路径丢了冻结的 model_pool"
    assert request.model_members == (member,), request.model_members
    assert request.credentials_client is not None

@pytest.mark.parametrize("mode", ["exhausted", "lost"])
async def test_b232_heartbeat_stop_cancels_local_execution_and_releases_slot(
    isolated_runtime: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module
    from sqlalchemy.exc import OperationalError

    factory = isolated_runtime
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_RETRY_SEC", 0.01)
    # 试验注入的失败等待执行器真正启动；预算必须覆盖准备阶段，不能用极小值把等待误判为耗尽。
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_BUDGET_SEC", 5.0)
    tenant_id, agent_id, user_id = f"slots-{uuid.uuid4().hex[:12]}", uuid.uuid4(), uuid.uuid4()
    supervisor = ExecutionSupervisor(max_concurrency=1)
    started = asyncio.Event()
    stopped = asyncio.Event()

    class _BlockedExecutor:
        async def run(self) -> AsyncIterator[ExecutorEvent]:
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                stopped.set()
            if False:  # pragma: no cover - 保持 async generator 形状
                yield ExecutorEvent(type="noop", data={})

    async def _blocked_factory(request: ExecutorRequest) -> RunExecutor:
        return _BlockedExecutor()

    resolve = FakeResolveClient(response=_resolve_response(agent_id))
    try:
        async with factory() as session:
            service = RunService(
                session,
                resolve,
                INSTANCE,
                NullPlatformSettingsClient(),
                executor_factory=_blocked_factory,
                supervisor=supervisor,
            )
            service._settings = service._settings.model_copy(
                update={"run_heartbeat_sec": 0.02}
            )
            if mode == "exhausted":
                async def _failing(_run: RunRecord, *, deadline: float | None = None) -> bool:
                    await started.wait()
                    raise OperationalError("UPDATE", {}, Exception("db down"))
                service._renew_lease = _failing  # type: ignore[method-assign]
            else:
                async def _denied(_run: RunRecord, *, deadline: float | None = None) -> bool:
                    await started.wait()
                    return False
                service._renew_lease = _denied  # type: ignore[method-assign]
            started_run = await service.start(
                _run_request(agent_id=agent_id, user_id=user_id, conversation_id=None),
                tenant_id,
            )
            iterator = started_run.events
            first = await anext(iterator)
            assert first.type == "run.created"
            await iterator.aclose()
        async with asyncio.timeout(5):
            await started.wait()
        begin = asyncio.get_running_loop().time()
        async with asyncio.timeout(5):
            while supervisor.execution_count != 0:
                await asyncio.sleep(0.01)
        elapsed = asyncio.get_running_loop().time() - begin
        assert elapsed < 1.5, f"心跳停止后本地执行/槽释放耗时应受固定预算约束：{elapsed:.3f}s"
        assert stopped.is_set(), "取消后本地执行必须已经结束，槽才能释放"
        state = await _run_state(factory, started_run.run_id)
        assert state.status == "RUNNING", "心跳耗尽/失权不得写终态"
        assert state.lease_owner == INSTANCE
        async with factory() as session:
            terminal_events = await session.scalar(
                sa.select(sa.func.count())
                .select_from(CanonicalEvent)
                .where(
                    CanonicalEvent.run_id == started_run.run_id,
                    CanonicalEvent.event_type.in_(
                        ("RUN_COMPLETED", "RUN_FAILED", "RUN_CANCELLED")
                    ),
                )
            )
            assert terminal_events == 0
        # 之后必须由既有 Reaper 兜底 RUN_ABANDONED，而不是等待故障执行器自行收尾
        from muad_agent_runtime.application.run_service import reap_abandoned_runs

        async with factory() as session, session.begin():
            row = await session.get(RunRecord, started_run.run_id)
            assert row is not None
            row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        assert await reap_abandoned_runs(factory) >= 1
        reaped = await _run_state(factory, started_run.run_id)
        assert (reaped.status, reaped.lease_owner, reaped.error_code) == (
            "FAILED",
            None,
            "RUN_ABANDONED",
        )
    finally:
        await supervisor.close()


async def _run_one_continuation(
    factory: async_sessionmaker[AsyncSession], source: _SeededRun,
) -> None:
    from unittest.mock import create_autospec

    from muad_agent_runtime.application.ports import CredentialsClient

    async def _unused_factory(request: ExecutorRequest) -> RunExecutor:
        raise AssertionError("fake restore must not build an executor")

    supervisor = ExecutionSupervisor(max_concurrency=1)
    execute = continuation_executor(
        FakeResolveClient(response=_resolve_response(source.agent_id)),
        create_autospec(CredentialsClient, instance=True),
        NullPlatformSettingsClient(),
        supervisor,
        _unused_factory,
        instance_id=INSTANCE,
    )
    pump = ContinuationPump(
        factory, supervisor, execute, instance_id=INSTANCE, lease_sec=60, poll_sec=0.05
    )
    try:
        assert await pump.run_once() == 1
        await _wait_until(lambda: supervisor.execution_count == 0)
    finally:
        await supervisor.close()


async def test_continuation_heartbeat_covers_preparation(
    isolated_runtime: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import continuation_execution
    from muad_agent_runtime.application import run_service as run_service_module

    factory = isolated_runtime
    source = await _seed_claimable_run(factory)
    original_process_settings = run_service_module.process_settings
    settings = original_process_settings().model_copy(update={"run_heartbeat_sec": 0.02})
    monkeypatch.setattr(run_service_module, "process_settings", lambda: settings)
    original_renew = RunService._renew_lease
    renewed = asyncio.Event()
    events: list[str] = []

    async def recording_renew(self: RunService, run: RunRecord, *, deadline: float | None = None) -> bool:
        result = await original_renew(self, run, deadline=deadline)
        events.append("renew")
        renewed.set()
        return result

    async def fake_restore(
        service: RunService,
        run: RunRecord,
        submission_id: uuid.UUID,
        *,
        start_event: ExecutorEvent | None,
        input_payload: Mapping[str, object] | None,
        heartbeat_task: asyncio.Task[None] | None = None,
        lifecycle: ExecutionLifecycle | None = None,
    ) -> None:
        assert start_event is None and input_payload is None
        assert heartbeat_task is not None and lifecycle is not None
        events.append("prep_started")
        await asyncio.wait_for(renewed.wait(), timeout=5)
        events.append("prep_done")

    monkeypatch.setattr(RunService, "_renew_lease", recording_renew)
    monkeypatch.setattr(continuation_execution, "_restore_and_run", fake_restore)
    await _run_one_continuation(factory, source)

    assert "prep_started" in events and "renew" in events and "prep_done" in events
    assert events.index("prep_started") < events.index("renew") < events.index("prep_done")


async def test_continuation_terminal_attempt_is_not_reclassified(
    isolated_runtime: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import continuation_execution

    factory = isolated_runtime
    source = await _seed_claimable_run(factory)
    finalize_calls: list[str] = []
    original_finalize = RunService._finalize_failed

    async def recording_finalize(self: RunService, *args: Any, **kwargs: Any) -> Any:
        finalize_calls.append("called")
        return await original_finalize(self, *args, **kwargs)

    async def fake_restore(
        service: RunService,
        run: RunRecord,
        submission_id: uuid.UUID,
        *,
        start_event: ExecutorEvent | None,
        input_payload: Mapping[str, object] | None,
        heartbeat_task: asyncio.Task[None] | None = None,
        lifecycle: ExecutionLifecycle | None = None,
    ) -> None:
        assert start_event is None and input_payload is None
        assert lifecycle is not None
        assert lifecycle.claim_terminal_intent()
        raise RuntimeError("terminal commit outcome already attempted")

    monkeypatch.setattr(RunService, "_finalize_failed", recording_finalize)
    monkeypatch.setattr(continuation_execution, "_restore_and_run", fake_restore)
    await _run_one_continuation(factory, source)

    assert finalize_calls == [], "已尝试过终态提交后外层不得再次结算"
    state = await _run_state(factory, source.run_id)
    assert state.status == "RUNNING"


@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
async def test_b232_wait_transitions_mark_active_yield_for_heartbeat_race(
    isolated_runtime: async_sessionmaker[AsyncSession],
    rollback: bool,
) -> None:
    from muad_agent_runtime.application.async_tools.continuation_service import (
        bind_execution_lifecycle,
        reset_execution_lifecycle,
    )
    from muad_agent_runtime.application.run_events import RUN_STAGE_EVENT

    factory = isolated_runtime
    source = await _seed_claimable_run(factory, with_skill=True)
    claimed = await claim_continuation(
        factory, instance_id=INSTANCE, lease_sec=60, run_id=source.run_id
    )
    assert claimed is not None
    wait = _WaitBoundaryExecution(factory, source, "WAITING_TOOL")
    lifecycle = ExecutionLifecycle()

    # 在真实阶段事件写入后、提交前失败，独立于事件是否批量写入。
    def fail_stage(
        _mapper: sa.orm.Mapper[CanonicalEvent], _conn: sa.Connection, event: CanonicalEvent
    ) -> None:
        if event.run_id == source.run_id and event.event_type == RUN_STAGE_EVENT:
            assert lifecycle.yield_in_progress
            raise RuntimeError("stage write failed before commit")

    token = bind_execution_lifecycle(lifecycle)
    try:
        if rollback:
            sa.event.listen(CanonicalEvent, "after_insert", fail_stage)
            with pytest.raises(RuntimeError, match="stage write failed"):
                await wait(claimed)
        else:
            await wait(claimed)
    finally:
        reset_execution_lifecycle(token)
        if rollback:
            sa.event.remove(CanonicalEvent, "after_insert", fail_stage)

    assert not lifecycle.yield_in_progress
    state = await _run_state(factory, source.run_id)
    if rollback:
        assert not lifecycle.active_yield
        assert state.status == "RUNNING" and state.lease_owner == INSTANCE
    else:
        assert lifecycle.active_yield
        assert state.status == "WAITING_TOOL" and state.lease_owner is None


class _CapacitySettingsClient:
    def __init__(self, *, revision: int, user_limit: int, tenant_limit: int) -> None:
        self._snapshot = PlatformSettingsSnapshot(
            revision=revision,
            settings={
                "capacity": {
                    "max_open_runs_per_user": user_limit,
                    "max_open_runs_per_tenant": tenant_limit,
                    "queue_wait_timeout_sec": 60,
                    "model_wait_timeout_sec": 30,
                }
            },
        )

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
        return self._snapshot


def _capacity_request(*, agent_id: uuid.UUID, user_id: uuid.UUID) -> RunRequest:
    return RunRequest(
        agent_id=agent_id,
        platform_user_id=user_id,
        conversation_id=None,
        channel=ChannelContext(
            type="WECOM", entry_id=ENTRY_ID, bot_id=f"capacity-{uuid.uuid4().hex[:8]}"
        ),
        message=MessageInput(id=f"msg-{uuid.uuid4()}", text="capacity"),
    )


async def _start_capacity_run(
    factory: async_sessionmaker[AsyncSession],
    settings_client: _CapacitySettingsClient,
    supervisor: ExecutionSupervisor,
    *,
    tenant_id: str,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    failure_event: asyncio.Event,
    events: dict[str, dict[uuid.UUID, asyncio.Event]],
    immediate: bool,
) -> uuid.UUID:
    async def executor_factory(request: ExecutorRequest) -> RunExecutor:
        run_id = request.run_context.run_id if request.run_context is not None else uuid.uuid4()
        if immediate:
            class _Immediate:
                async def run(self) -> AsyncIterator[ExecutorEvent]:
                    yield ExecutorEvent(
                        type="runner.outcome",
                        data={"status": "COMPLETED", "final_text": "ok"},
                    )
            return _Immediate()
        started = events.setdefault("started", {}).setdefault(run_id, asyncio.Event())
        stopped = events.setdefault("stopped", {}).setdefault(run_id, asyncio.Event())

        class _Blocked:
            async def run(self) -> AsyncIterator[ExecutorEvent]:
                started.set()
                try:
                    await asyncio.sleep(60)
                finally:
                    stopped.set()
                if False:  # pragma: no cover
                    yield ExecutorEvent(type="noop", data={})

        return _Blocked()

    async with factory() as session:
        service = RunService(
            session,
            FakeResolveClient(response=_resolve_response(agent_id)),
            INSTANCE,
            settings_client,
            executor_factory=executor_factory,
            supervisor=supervisor,
        )
        service._settings = service._settings.model_copy(
            update={"run_heartbeat_sec": 0.02}
        )
        if not immediate:
            from sqlalchemy.exc import OperationalError

            async def _failing(_run: RunRecord, *, deadline: float | None = None) -> bool:
                await failure_event.wait()
                raise OperationalError("UPDATE", {}, Exception("db down"))

            service._renew_lease = _failing  # type: ignore[method-assign]
        started_run = await service.start(
            _capacity_request(agent_id=agent_id, user_id=user_id),
            tenant_id,
        )
    if immediate:
        return started_run.run_id
    async with asyncio.timeout(5):
        while started_run.run_id not in events["started"]:
            await asyncio.sleep(0.01)
        await events["started"][started_run.run_id].wait()
    return started_run.run_id


async def test_b232_db_outage_releases_local_slots_but_user_admission_needs_reaper(
    isolated_runtime: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module
    from muad_api import AppError
    from muad_api.error_codes import ErrorCode

    factory = isolated_runtime
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_RETRY_SEC", 0.01)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_BUDGET_SEC", 0.05)
    settings_client = _CapacitySettingsClient(revision=1, user_limit=2, tenant_limit=3)
    tenant_id = f"slots-{uuid.uuid4().hex[:12]}"
    user_a = uuid.uuid4()
    failure_event = asyncio.Event()
    events: dict[str, dict[uuid.UUID, asyncio.Event]] = {"started": {}, "stopped": {}}
    supervisor = ExecutionSupervisor(max_concurrency=3)
    try:
        a_runs = [
            await _start_capacity_run(
                factory, settings_client, supervisor, tenant_id=tenant_id,
                agent_id=uuid.uuid4(), user_id=user_a, failure_event=failure_event,
                events=events, immediate=False,
            )
            for _ in range(2)
        ]
        await _wait_until(lambda: all(events["started"][rid].is_set() for rid in a_runs))
        failure_event.set()
        await _wait_until(lambda: supervisor.execution_count == 0)
        for run_id in a_runs:
            assert events["stopped"][run_id].is_set()
            state = await _run_state(factory, run_id)
            assert state.status == "RUNNING" and state.lease_owner == INSTANCE

        # ① 不同用户（有可用 PG 额度）在本地槽释放后可立即获得槽并完成。
        user_b = uuid.uuid4()
        b_id = await _start_capacity_run(
            factory, settings_client, supervisor, tenant_id=tenant_id,
            agent_id=uuid.uuid4(), user_id=user_b, failure_event=failure_event,
            events=events, immediate=True,
        )
        b_final = await _wait_state(factory, b_id, lambda item: item.status == "COMPLETED", timeout=5)
        assert b_final.status == "COMPLETED"

        # ② 同一用户达到 USER 上限：即使本地槽空闲，在 Reaper 释放 PG 准入前仍被拒绝。
        with pytest.raises(AppError) as denied:
            await _start_capacity_run(
                factory, settings_client, supervisor, tenant_id=tenant_id,
                agent_id=uuid.uuid4(), user_id=user_a, failure_event=failure_event,
                events=events, immediate=True,
            )
        assert denied.value.code == ErrorCode.RUN_CAPACITY_EXCEEDED

        async with factory() as session, session.begin():
            rows = list(await session.scalars(sa.select(RunRecord).where(RunRecord.id.in_(a_runs))))
            for row in rows:
                row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        from muad_agent_runtime.application.run_service import reap_abandoned_runs

        assert await reap_abandoned_runs(factory) >= 1
        a_retry = await _start_capacity_run(
            factory, settings_client, supervisor, tenant_id=tenant_id,
            agent_id=uuid.uuid4(), user_id=user_a, failure_event=failure_event,
            events=events, immediate=True,
        )
        await _wait_state(factory, a_retry, lambda item: item.status == "COMPLETED", timeout=5)
    finally:
        await supervisor.close()


async def test_b232_db_outage_releases_local_slots_but_tenant_admission_needs_reaper(
    isolated_runtime: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module
    from muad_api import AppError
    from muad_api.error_codes import ErrorCode

    factory = isolated_runtime
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_RETRY_SEC", 0.01)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_BUDGET_SEC", 0.05)
    settings_client = _CapacitySettingsClient(revision=1, user_limit=2, tenant_limit=2)
    tenant_id = f"slots-{uuid.uuid4().hex[:12]}"
    failure_event = asyncio.Event()
    events: dict[str, dict[uuid.UUID, asyncio.Event]] = {"started": {}, "stopped": {}}
    supervisor = ExecutionSupervisor(max_concurrency=2)
    try:
        stuck = [
            await _start_capacity_run(
                factory, settings_client, supervisor, tenant_id=tenant_id,
                agent_id=uuid.uuid4(), user_id=uuid.uuid4(), failure_event=failure_event,
                events=events, immediate=False,
            )
            for _ in range(2)
        ]
        await _wait_until(lambda: all(events["started"][rid].is_set() for rid in stuck))
        failure_event.set()
        await _wait_until(lambda: supervisor.execution_count == 0)
        for run_id in stuck:
            state = await _run_state(factory, run_id)
            assert state.status == "RUNNING"

        with pytest.raises(AppError) as denied:
            await _start_capacity_run(
                factory, settings_client, supervisor, tenant_id=tenant_id,
                agent_id=uuid.uuid4(), user_id=uuid.uuid4(), failure_event=failure_event,
                events=events, immediate=True,
            )
        assert denied.value.code == ErrorCode.RUN_CAPACITY_EXCEEDED

        async with factory() as session, session.begin():
            row = await session.get(RunRecord, stuck[0])
            assert row is not None
            row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        from muad_agent_runtime.application.run_service import reap_abandoned_runs

        assert await reap_abandoned_runs(factory) >= 1
        fresh = await _start_capacity_run(
            factory, settings_client, supervisor, tenant_id=tenant_id,
            agent_id=uuid.uuid4(), user_id=uuid.uuid4(), failure_event=failure_event,
            events=events, immediate=True,
        )
        await _wait_state(factory, fresh, lambda item: item.status == "COMPLETED", timeout=5)
    finally:
        await supervisor.close()


async def _resume_after_answer(
    factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID,
) -> datetime:
    async with factory.begin() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None and row.deadline_at is not None
        deadline = row.deadline_at
        await transition_human_resume(session, row)
        assert row.queue_deadline_at == deadline
        return deadline


async def test_delayed_reclaim_and_callback_cannot_touch_new_segment(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    queried, resume = asyncio.Event(), asyncio.Event()

    class PauseAfterQuery(AsyncSession):
        async def close(self) -> None:
            await super().close()
            queried.set()
            await resume.wait()

    factory = isolated_runtime
    observed = async_sessionmaker(runtime_db.get_engine(), class_=PauseAfterQuery)
    seed = await _seed_claimable_run(factory)
    supervisor, segments = ExecutionSupervisor(max_concurrency=1), _BlockedSegments()
    pump = ContinuationPump(factory, supervisor, segments, instance_id=INSTANCE, lease_sec=60)
    assert await pump.run_once() == 1
    old, = supervisor.active_slots()
    async with factory.begin() as session:
        await release_lease_and_wait(session, run_id=seed.run_id, conversation_id=seed.conversation_id)
    delayed = asyncio.create_task(reclaim_stale_executions(observed, supervisor, instance_id=INSTANCE))
    try:
        await asyncio.wait_for(queried.wait(), timeout=3)
        segments.release(seed.run_id)
        await _wait_until(lambda: supervisor.free_slots == 1)
        deadline = await _resume_after_answer(factory, seed.run_id)
        next_pump = ContinuationPump(
            factory, supervisor, _BlockedSegments(), instance_id=INSTANCE, lease_sec=60,
        )
        assert await next_pump.run_once() == 1
        current, = supervisor.active_slots()
        assert current.run_id == old.run_id and current.epoch == old.epoch + 1
        assert current.task is not old.task
        wake = asyncio.Event()
        assert supervisor.defer_if_active(current.run_id, wake.set)
        resume.set()
        assert await asyncio.wait_for(delayed, timeout=3) == 0
        supervisor._finished(old)
        assert supervisor.active_slots() == (current,) and not current.task.cancelling()
        assert supervisor.free_slots == 0 and not wake.is_set()
        async with factory() as session:
            row = await session.get(RunRecord, current.run_id)
            assert row is not None and row.deadline_at == deadline
        assert supervisor.reclaim(current)
        await asyncio.wait_for(wake.wait(), timeout=3)
    finally:
        resume.set()
        await asyncio.gather(delayed)
        await supervisor.close()


async def test_supervision_uses_one_query_and_fences_same_owner_new_epoch(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    factory = isolated_runtime
    seed = await _seed_claimable_run(factory)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    pump = ContinuationPump(factory, supervisor, _BlockedSegments(), instance_id=INSTANCE, lease_sec=60)
    try:
        with _capture_sql(runtime_db.get_engine()) as idle:
            assert await reclaim_stale_executions(factory, supervisor, instance_id=INSTANCE) == 0
        assert not idle
        assert await pump.run_once() == 1
        with _capture_sql(runtime_db.get_engine()) as checks:
            assert await reclaim_stale_executions(factory, supervisor, instance_id=INSTANCE) == 0
        assert len(checks) == 1
        assert all(key in checks[0] for key in (
            "execution_epoch", "status", "lease_owner", "lease_until", "statement_timestamp()",
        ))
        async with factory.begin() as session:
            await session.execute(sa.update(RunRecord).where(
                RunRecord.id == seed.run_id, RunRecord.tenant_id == seed.tenant_id,
            ).values(execution_epoch=RunRecord.execution_epoch + 1))
        assert await reclaim_stale_executions(factory, supervisor, instance_id=INSTANCE) == 1
        await _wait_until(lambda: supervisor.free_slots == 1)
        assert (await _run_state(factory, seed.run_id)).status == "RUNNING"
    finally:
        await supervisor.close()


class _DelayedQueueWake(RuntimeWakeupHint):
    """让新直领抢在泵恢复前到达，独立检查是否仍有全局领取机会。"""

    def __init__(self) -> None:
        super().__init__()
        self.sleeping, self.notified, self.resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wait(self, timeout: float, *, topic: str) -> None:
        self.sleeping.set()
        await super().wait(timeout, topic=topic)
        self.notified.set()
        await self.resume.wait()


async def _launch_input(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[RunRecord, LaunchCandidate]:
    seed = await _seed_claimable_run(factory)
    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        submission = await session.scalar(sa.select(RunSubmission.id).where(
            RunSubmission.run_id == seed.run_id, RunSubmission.tenant_id == seed.tenant_id,
        ))
        assert run is not None and submission is not None
        return run, LaunchCandidate.of(run, submission)


async def _unexpected_stream() -> AsyncIterator[ExecutorEvent]:
    yield ExecutorEvent(type="message.delta", data={"delta": "unexpected"})


async def test_single_slot_gives_backlog_first_claim_under_direct_load(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    factory = isolated_runtime
    supervisor, hint = ExecutionSupervisor(max_concurrency=1), _DelayedQueueWake()
    segments, release = _BlockedSegments(), asyncio.Event()
    pump = ContinuationPump(
        factory, supervisor, segments, instance_id=INSTANCE, lease_sec=60, poll_sec=60, wakeup=hint,
    )
    task = asyncio.create_task(pump.run_forever())
    try:
        await asyncio.wait_for(hint.sleeping.wait(), timeout=3)
        assert await occupy_slot(supervisor, uuid.uuid4(), release.wait)
        cancelled = await _seed_claimable_run(factory)
        oldest = await _seed_claimable_run(factory)
        async with factory.begin() as session:
            await session.execute(sa.update(RunRecord).where(
                RunRecord.id == cancelled.run_id, RunRecord.tenant_id == cancelled.tenant_id,
            ).values(cancel_requested=True))
        arrivals = [await _launch_input(factory) for _ in range(5)]
        async with factory() as session:
            service = RunService(
                session, FakeResolveClient(_resolve_response(oldest.agent_id)), INSTANCE,
                NullPlatformSettingsClient(), supervisor=supervisor,
            )
            with _capture_sql(runtime_db.get_engine()) as direct:
                for run, candidate in arrivals[:2]:
                    await service._launch_execution(run, _unexpected_stream(), candidate)
                await asyncio.wait_for(hint.notified.wait(), timeout=3)
                release.set()
                await _wait_until(lambda: supervisor.free_slots == 1)
                for run, candidate in arrivals[2:]:
                    await service._launch_execution(run, _unexpected_stream(), candidate)
        assert not direct and hint.generation("continuation") == 1
        hint.resume.set()
        await _wait_until(lambda: segments.occupied() == (oldest.run_id,))
        assert supervisor.free_slots == 0
        assert (await _run_state(factory, cancelled.run_id)).execution_epoch == 0
        segments.release(oldest.run_id)
        await _wait_until(lambda: len(segments.occupied()) == 2)
        assert segments.occupied()[1] == arrivals[0][0].id
    finally:
        hint.resume.set()
        await supervisor.close()
        await asyncio.wait_for(task, timeout=3)


async def test_direct_launch_keeps_its_submission_and_material(
    isolated_runtime: async_sessionmaker[AsyncSession],
) -> None:
    run, launch = await _launch_input(isolated_runtime)
    supervisor, release = ExecutionSupervisor(max_concurrency=1), asyncio.Event()
    material = object()
    seen: list[object] = []

    async def stream() -> AsyncIterator[ExecutorEvent]:
        seen.append(material)
        await release.wait()
        yield ExecutorEvent(type="message.delta", data={"delta": "test"})

    try:
        async with isolated_runtime() as session:
            service = RunService(
                session, FakeResolveClient(_resolve_response(run.agent_id)), INSTANCE,
                NullPlatformSettingsClient(), supervisor=supervisor,
            )
            stale = LaunchCandidate.of(run, uuid.uuid4())
            await service._launch_execution(run, stream(), stale)
            assert not seen and supervisor.free_slots == 1
            await service._launch_execution(run, stream(), launch)
        await _wait_until(lambda: bool(seen))
        current, = supervisor.active_slots()
        assert current.run_id == launch.id
        assert current.epoch == run.execution_epoch == launch.execution_epoch + 1
        assert seen == [material]
        assert (await _run_state(isolated_runtime, run.id)).execution_epoch == current.epoch
    finally:
        await supervisor.close()


async def test_close_prevents_installing_an_inflight_direct_claim() -> None:
    supervisor = ExecutionSupervisor(max_concurrency=1)
    entered, release, executed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run() -> None:
        executed.set()

    async def claim(_excluded: frozenset[uuid.UUID]) -> ClaimedExecution:
        entered.set()
        await release.wait()
        return ClaimedExecution(uuid.uuid4(), 1, run)

    launching = asyncio.create_task(supervisor.claim_and_submit(claim, on_full=executed.set))
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert supervisor.free_slots == 0 and supervisor.execution_count == 0
    await supervisor.close()
    release.set()
    assert not await asyncio.wait_for(launching, timeout=2)
    assert supervisor.free_slots == 1 and not executed.is_set()
