"""B-260 / B-06：共享事件追尾、提交后唤醒及补查（TASK-060；design §3.2 / §3.6 / §3.7）。

真实边界（不 mock 存储或租约）：

- **真实 Runtime 业务服务**：`RunService.start` 受理 + 真实 `AgentRunnerExecutor` →
  `AgentRunner` → `OpenAICompatibleProvider` 调用链；装配只决定模型端点在哪儿，不替换
  存储、租约或执行器；写入侧就是生产路径（`_persist_event` / `_finalize_run` 提交后唤醒）。
- **真实 HTTP 模型探针**：进程内 uvicorn 的 `text/event-stream` 端点，按脚本逐块下发正文；
  块间节拍与闸门都发生在真实 socket 上，不是 provider 替身。
- **隔离 PostgreSQL**（空库 + `alembic upgrade head`，跑完即 drop）与隔离 Redis 号位：
  会话/Run/canonical 事件/租约都是真实行，`seq` 由真实 `EventWriter` 在会话行锁内分配；
  Redis 用真实连接（含第二个连接跨进程发布提示），故障用不可达端口模拟。
- **真实连接池事实**：`yield` 是否占用数据库连接直接读真实引擎池的 `checkedout()`。

关键断言（契约逐项）：

1. **同 Run/会话共享上游追尾**：观察者数量不线性放大上游读取轮次（1 个 vs 3 个订阅者对同一
   事件序列的共享读取轮次不随观察者增长）；每个订阅者各自拿到完整且不重复的 seq 序列。
2. **提交后唤醒**：等待中的订阅者在远小于补查周期（30s）的预算内收到提交后的行——到达只能
   由"提交后唤醒"解释，不是轮询空转。
3. **补查**：断线重连按水位补拉缺失区间（不丢不重）；Redis hint 故障（不可达）时按 PG 有界
   补查继续投递，降级可见（`fallback_polls` / `hint_degraded`）；真实 Redis Pub/Sub 的另一
   连接发布提示同样能唤醒（跨进程语义）。
4. **退出 session 才 yield**：订阅者暂停消费时，进程池里没有本模块占用的连接；继续消费能拿到
   期间新提交的行。**心跳不推进业务游标**：SSE 心跳帧与业务序号无关，心跳期间提交的行仍按
   连续 seq 送出（不跳号）。
5. **过滤跳号 / 重复 seq / checkpoint / 游标分型**：内部事件被过滤造成的 canonical 跳号是合法
   事实（不判丢包、不补拉循环，也不是游标过期）；`seq <= 游标` 的行一律不重复产出；
   `checkpoint` 只回真实持久水位、不另分配 canonical seq；超前游标 `CURSOR_AHEAD`、已过期
   游标 `CURSOR_EXPIRED` 分别显式失败。
6. **重建快照不混 Run / 终态不先于最后持久正文**：Run 作用域的流不夹带同会话其它 Run 的行；
   终态行排在全部已持久正文之后；Run 行已终态而缺终态行（Reaper 路径）时，合成终态仍在全部
   已持久正文之后。
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from muad_agent_core.agent import AgentRunner
from muad_agent_core.hooks import HookPipeline
from muad_agent_core.model import OpenAICompatibleProvider
from muad_agent_core.tools import ToolRegistry
from muad_agent_runtime.application import event_tail_hub
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.event_tail_hub import (
    CanonicalEventView,
    EventTailHub,
    NullWakeupHint,
    RedisWakeupHint,
    TailBatch,
    _Channel,
)
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorEvent,
    ExecutorFactory,
    ExecutorRequest,
    RunExecutor,
)
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.public_events import project_public_stream_event
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService, RunStart
from muad_agent_runtime.application.sse import HEARTBEAT_FRAME, iter_sse_frames
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, Conversation, RunRecord
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common.db_counters import current_stage
from muad_contracts import (
    ChannelContext,
    MessageInput,
    ResolvedAgent,
    ResolveDefinitionResponse,
    ResolvedModel,
    RunRequest,
    RunStatus,
)
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import QueuePool

from agent_runtime.conftest import FakeResolveClient

ENTRY_ID = uuid.uuid4()

pytestmark = pytest.mark.integration

WAIT_TIMEOUT_SEC = 20.0
POLL_SEC = 0.05
#: 唤醒预算：补查周期被故意设成 30s，任何小于它的到达都只能由"提交后唤醒"解释。
WAKEUP_BUDGET_SEC = 5.0
#: 远端补查周期（用例内构造的 hub）：远大于唤醒预算，专门用来区分唤醒与轮询。
FAR_FALLBACK_SEC = 30.0
#: 本地有界补查周期（hint 故障退化路径）：比唤醒预算小一个量级。
NEAR_FALLBACK_SEC = 0.2
DELTA_STREAM_TYPE = "message.delta"
TERMINAL_STREAM_TYPES = ("run.completed", "run.failed")
INTERNAL_STREAM_TYPE = "model.started"


# --------------------------------------------------------------------------- #
# 隔离数据存储与真实 HTTP 模型探针
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class TailTenant:
    tenant_id: str
    agent_id: uuid.UUID
    user_id: uuid.UUID


@pytest.fixture
async def tail_tenant(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[TailTenant]:
    """隔离 PostgreSQL/Redis 号位 + Runtime 进程环境；跑完 drop，不触碰共享 dev 库。"""
    monkeypatch.setenv("DATABASE_URL", async_tool_datastore["database_url"])
    monkeypatch.setenv("REDIS_URL", async_tool_datastore["redis_url"])
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("CONSOLE_PLATFORM_URL", "http://127.0.0.1:9")
    await runtime_db.dispose_engine()
    try:
        yield TailTenant(
            tenant_id=f"tail-{uuid.uuid4().hex[:12]}",
            agent_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
        )
    finally:
        await runtime_db.dispose_engine()


@dataclass
class ModelProbeScript:
    """真实 SSE 探针脚本：起始闸门 + 正文块序列 + 块间节拍 + "发完第 N 块后等放行"。"""

    chunks: tuple[str, ...]
    gap_sec: float = 0.0
    hold_after: int = 0
    start_gate: asyncio.Event | None = None
    release: asyncio.Event = field(default_factory=asyncio.Event)
    sent: int = 0

    @property
    def full_text(self) -> str:
        return "".join(self.chunks)


def _chunk_frame(text: str, *, finish_reason: str | None = None) -> str:
    choice: dict[str, Any] = {"index": 0, "delta": {"content": text} if text else {}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return "data: " + json.dumps({"choices": [choice]}) + "\n\n"


async def _probe_frames(script: ModelProbeScript) -> AsyncIterator[str]:
    if script.start_gate is not None:
        await script.start_gate.wait()
    for index, text in enumerate(script.chunks, start=1):
        if index > 1 and script.gap_sec > 0:
            await asyncio.sleep(script.gap_sec)
        script.sent = index
        yield _chunk_frame(text)
        if index == script.hold_after:
            await script.release.wait()
    yield _chunk_frame("", finish_reason="stop")
    yield "data: [DONE]\n\n"


def _probe_app(script: ModelProbeScript) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def completions(request: Request) -> StreamingResponse:
        await request.json()
        return StreamingResponse(_probe_frames(script), media_type="text/event-stream")

    return app


@asynccontextmanager
async def model_probe(script: ModelProbeScript) -> AsyncIterator[str]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = uvicorn.Server(uvicorn.Config(_probe_app(script), log_level="error", lifespan="off"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
    finally:
        script.release.set()
        if script.start_gate is not None:
            script.start_gate.set()
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        listener.close()


# --------------------------------------------------------------------------- #
# 真实业务服务与真实订阅者
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class StartedRun:
    service: RunService
    supervisor: ExecutionSupervisor
    session: AsyncSession
    start: RunStart

    @property
    def run_id(self) -> uuid.UUID:
        return self.start.run_id

    @property
    def conversation_id(self) -> uuid.UUID:
        return self.start.conversation_id


def _resolve_response(tenant: TailTenant, base_url: str) -> ResolveDefinitionResponse:
    return ResolveDefinitionResponse(
        agent=ResolvedAgent(
            id=tenant.agent_id,
            key="tail-agent",
            revision=1,
            instructions="fixed instructions",
            runtime_config={},
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="probe",
            base_url=base_url,
            api_key="probe-credential",
            params={"temperature": 0.0, "max_tokens": 256},
        ),
        skills=[],
        mcp_servers=[],
    )


def _run_request(tenant: TailTenant) -> RunRequest:
    return RunRequest(
        agent_id=tenant.agent_id,
        platform_user_id=tenant.user_id,
        channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        message=MessageInput(id=f"msg-{uuid.uuid4()}", text="共享追尾正文"),
    )


def _real_executor_factory() -> ExecutorFactory:
    async def factory(request: ExecutorRequest) -> RunExecutor:
        provider = OpenAICompatibleProvider(
            base_url=request.model.base_url,
            model=request.model.model_id,
            api_key=request.model.api_key or None,
        )
        runner = AgentRunner(
            provider=provider,
            registry=ToolRegistry(),
            hooks=HookPipeline(),
            runtime_events=request.runtime_events,
        )
        return AgentRunnerExecutor(runner=runner, request=request, close=provider.aclose)

    return factory


def _run_service(
    tenant: TailTenant, hub: EventTailHub, *, base_url: str
) -> tuple[RunService, AsyncSession, ExecutionSupervisor]:
    """真实 RunService：注入本用例的共享追尾 hub；执行器仍是生产真实链路。"""
    session = get_session_factory()()
    supervisor = ExecutionSupervisor()
    service = RunService(
        session,
        FakeResolveClient(response=_resolve_response(tenant, base_url)),
        "shared-tail-instance",
        NullPlatformSettingsClient(),
        executor_factory=_real_executor_factory(),
        supervisor=supervisor,
        tail_hub=hub,
    )
    return service, session, supervisor


@asynccontextmanager
async def started_run(
    tenant: TailTenant, base_url: str, *, hub: EventTailHub, release: asyncio.Event | None = None
) -> AsyncIterator[StartedRun]:
    service, session, supervisor = _run_service(tenant, hub, base_url=base_url)
    try:
        start = await service.start(_run_request(tenant), tenant.tenant_id)
        yield StartedRun(service=service, supervisor=supervisor, session=session, start=start)
    finally:
        if release is not None:
            release.set()
        await supervisor.close()
        await session.close()


class TailRecorder:
    """真实订阅者：后台消费 `hub.tail` 的批次；行/滞后/checkpoint 全部留痕，不打断生成器。"""

    def __init__(
        self,
        hub: EventTailHub,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        after_seq: int = 0,
        gate: asyncio.Event | None = None,
    ) -> None:
        self._hub = hub
        self._tenant_id = tenant_id
        self._conversation_id = conversation_id
        self._after_seq = after_seq
        self._gate = gate
        self.rows: list[CanonicalEventView] = []
        self.batches = 0
        self.caught_up_batches = 0
        self.lagged_batches = 0
        self.checkpoints: list[int] = []
        self.error: BaseException | None = None
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        try:
            async for batch in self._hub.tail(
                tenant_id=self._tenant_id,
                conversation_id=self._conversation_id,
                after_seq=self._after_seq,
            ):
                self.batches += 1
                if batch.lagged:
                    self.lagged_batches += 1
                if batch.caught_up:
                    self.caught_up_batches += 1
                    self.checkpoints.append(batch.through_seq)
                self.rows.extend(batch.rows)
                self._queue.put_nowait(batch)
                if self._gate is not None:
                    # 消费者暂停：生成器悬停在 yield，谁都不请求下一批（真实慢消费者）。
                    await self._gate.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 订阅异常留给用例显式断言，不静默
            self.error = exc
            self._queue.put_nowait(exc)

    async def _next_batch(self, *, timeout: float) -> TailBatch:
        item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        if isinstance(item, BaseException):
            raise AssertionError(f"订阅失败：{item!r}") from item
        return item

    async def wait_rows(self, minimum: int, *, timeout: float = WAIT_TIMEOUT_SEC) -> None:
        deadline = time.monotonic() + timeout
        while len(self.rows) < minimum:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pytest.fail(f"追尾等待超时：已收 {len(self.rows)} 行，期望至少 {minimum} 行")
            await self._next_batch(timeout=remaining)

    async def wait_caught_up(self, *, timeout: float = WAIT_TIMEOUT_SEC) -> None:
        """等到订阅者追平水位：此刻唤醒已注册，之后提交的行由唤醒而非轮询送到。"""
        if self.caught_up_batches:
            return
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pytest.fail("追尾等待超时：订阅者没有追平水位")
            batch = await self._next_batch(timeout=remaining)
            if batch.caught_up:
                return

    async def wait_through_seq(self, seq: int, *, timeout: float = WAIT_TIMEOUT_SEC) -> None:
        """等到已提交到 `seq` 的行被送达（补查路径的确定性条件）。"""
        deadline = time.monotonic() + timeout
        while not (self.rows and self.rows[-1].seq >= seq):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pytest.fail(f"追尾等待超时：未送达 seq {seq}（已到 {self.seqs[-1:] or '无'}）")
            await self._next_batch(timeout=remaining)

    async def close(self) -> None:
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task

    @property
    def seqs(self) -> list[int]:
        return [row.seq for row in self.rows]


# --------------------------------------------------------------------------- #
# 通用等待/读取辅助（全部读真实 PG 事实）
# --------------------------------------------------------------------------- #


async def _wait_for(
    predicate: Callable[[], bool], *, what: str, timeout: float = WAIT_TIMEOUT_SEC
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(POLL_SEC)
    pytest.fail(f"等待超时（{timeout}s）：{what}")


async def _wait_until(
    predicate: Callable[[], Awaitable[bool]], *, what: str, timeout: float = WAIT_TIMEOUT_SEC
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(POLL_SEC)
    pytest.fail(f"等待超时（{timeout}s）：{what}")


async def _drain_run(start: RunStart) -> list[ExecutorEvent]:
    return [event async for event in start.events]


async def _collect_events(
    events: AsyncIterator[ExecutorEvent], *, limit: int, timeout: float = WAIT_TIMEOUT_SEC
) -> list[ExecutorEvent]:
    """按上限收集事件后主动关闭流（Run 仍在执行时流本应保持打开）。"""
    collected: list[ExecutorEvent] = []

    async def consume() -> None:
        async for event in events:
            collected.append(event)
            if len(collected) >= limit:
                return

    try:
        await asyncio.wait_for(consume(), timeout=timeout)
    finally:
        await events.aclose()
    return collected


async def _watermark(hub: EventTailHub, tenant: TailTenant, conversation_id: uuid.UUID) -> int:
    return await hub.watermark(tenant_id=tenant.tenant_id, conversation_id=conversation_id)


async def _run_status(run_id: uuid.UUID) -> str | None:
    async with get_session_factory()() as session:
        return await session.scalar(sa.select(RunRecord.status).where(RunRecord.id == run_id))


async def _wait_run_terminal(run_id: uuid.UUID) -> None:
    async def terminal() -> bool:
        status = await _run_status(run_id)
        return status is not None and status in {str(item) for item in _TERMINAL_STATUSES}

    await _wait_until(terminal, what="Run 行进入终态（终态行与状态同事务提交）")


_TERMINAL_STATUSES = (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)


async def _wait_all_caught_up(
    recorders: Sequence[TailRecorder],
    hub: EventTailHub,
    tenant: TailTenant,
    conversation_id: uuid.UUID,
) -> int:
    async def caught_up() -> bool:
        watermark = await _watermark(hub, tenant, conversation_id)
        return all(rec.rows and rec.rows[-1].seq >= watermark for rec in recorders)

    await _wait_until(caught_up, what="全部订阅者追平真实持久水位")
    return await _watermark(hub, tenant, conversation_id)


async def _wait_delta_committed(
    recorders: Sequence[TailRecorder],
    hub: EventTailHub,
    tenant: TailTenant,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
) -> None:
    """本 Run 的第一块增量已提交且全部订阅者已追平：此刻"流式中"事实成立，可以开始计量。"""

    async def committed() -> bool:
        async with get_session_factory()() as session:
            count = await session.scalar(
                sa.select(sa.func.count())
                .select_from(CanonicalEvent)
                .where(
                    CanonicalEvent.run_id == run_id,
                    CanonicalEvent.stream_type == DELTA_STREAM_TYPE,
                    CanonicalEvent.is_deleted.is_(False),
                )
            )
        return bool(count) and await _all_caught_up(recorders, hub, tenant, conversation_id)

    await _wait_until(committed, what="本 Run 第一块增量已提交且全部订阅者追平")


async def _all_caught_up(
    recorders: Sequence[TailRecorder],
    hub: EventTailHub,
    tenant: TailTenant,
    conversation_id: uuid.UUID,
) -> bool:
    watermark = await _watermark(hub, tenant, conversation_id)
    return all(rec.rows and rec.rows[-1].seq >= watermark for rec in recorders)


def _checked_out_connections() -> int:
    engine = get_engine()
    pool = cast(QueuePool, engine.sync_engine.pool)
    return pool.checkedout()


async def _seed_conversation(
    tenant: TailTenant,
    *,
    status: str = "RUNNING",
    conversation_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """真实会话 + Run 行（本用例只验证追尾对既有持久事实的读取，不重跑受理事务）。"""
    async with get_session_factory()() as session:
        if conversation_id is None:
            conversation = Conversation(
                tenant_id=tenant.tenant_id,
                user_id=tenant.user_id,
                agent_id=tenant.agent_id,
                status="ACTIVE",
                last_seq=0,
            )
            session.add(conversation)
            await session.flush()
            conversation_id = conversation.id
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            user_id=tenant.user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="seed",
            deadline_at=datetime.now(UTC) + timedelta(minutes=5),
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
        )
        session.add(run)
        await session.commit()
        return conversation_id, run.id


async def _append_rows(
    tenant: TailTenant,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    rows: list[tuple[str, str | None, dict[str, Any]]],
) -> list[int]:
    """真实 `EventWriter`：会话行锁内分配 seq（与生产写入同一条路径）。"""
    async with get_session_factory()() as session:
        writer = EventWriter(session)
        seqs = [
            await writer.append(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                run_id=run_id,
                event_type=event_type,
                stream_type=stream_type,
                payload=payload,
            )
            for event_type, stream_type, payload in rows
        ]
        await session.commit()
    return seqs


async def _soft_delete_through(conversation_id: uuid.UUID, seq: int) -> None:
    """保留策略的真实状态：最早可用行被淘汰（TASK-069 的清理动作在本用例只建立状态）。"""
    async with get_session_factory()() as session:
        await session.execute(
            sa.update(CanonicalEvent)
            .where(CanonicalEvent.conversation_id == conversation_id, CanonicalEvent.seq <= seq)
            .values(is_deleted=True)
        )
        await session.commit()


async def _set_run_status(run_id: uuid.UUID, status: str) -> None:
    """Reaper 路径的真实状态转换（本用例只建立状态，不重跑回收循环）。"""
    async with get_session_factory()() as session:
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run_id)
            .values(status=status, error_code="RUN_ABANDONED", update_time=sa.func.now())
        )
        await session.commit()


async def _canonical_row_count(conversation_id: uuid.UUID) -> int:
    async with get_session_factory()() as session:
        return int(
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(CanonicalEvent)
                .where(CanonicalEvent.conversation_id == conversation_id)
            )
        )


def _assert_complete_and_unique(recorder: TailRecorder, watermark: int) -> None:
    """每个订阅者都拿到 {1..watermark} 恰好一次：不丢（无缺口）、不重（无重复 seq）。"""
    seqs = recorder.seqs
    assert seqs == sorted(seqs), f"seq 必须递增：{seqs}"
    assert len(seqs) == len(set(seqs)), f"同一订阅者不得重复收到 seq：{seqs}"
    assert seqs == list(range(1, watermark + 1)), f"应无缺口地覆盖 {watermark} 行，实际 {seqs}"


# --------------------------------------------------------------------------- #
# 场景 1：同会话共享上游追尾 + 提交后唤醒
# --------------------------------------------------------------------------- #


async def _measure_shared_rounds(
    tenant: TailTenant, hub: EventTailHub, *, subscribers: int, chunks: tuple[str, ...]
) -> tuple[int, int]:
    """一个真实 Run（首块后闸门）配 N 个订阅者：返回（上游读取轮次增量，真实水位）。"""
    script = ModelProbeScript(chunks=chunks, hold_after=1)
    async with model_probe(script) as base_url, started_run(
        tenant, base_url, hub=hub, release=script.release
    ) as running:
        recorders = [
            TailRecorder(
                hub,
                tenant_id=tenant.tenant_id,
                conversation_id=running.conversation_id,
                after_seq=0,
            )
            for _ in range(subscribers)
        ]
        try:
            await asyncio.gather(*(rec.wait_caught_up() for rec in recorders))
            await _wait_delta_committed(
                recorders, hub, tenant, running.conversation_id, running.run_id
            )
            assert script.sent == 1 and not script.release.is_set(), "探针停在第二块之前"
            before = hub.stats().upstream_rounds
            started = time.monotonic()
            script.release.set()
            await _wait_run_terminal(running.run_id)
            watermark = await _wait_all_caught_up(
                recorders, hub, tenant, running.conversation_id
            )
            elapsed = time.monotonic() - started
        finally:
            await asyncio.gather(*(rec.close() for rec in recorders))
        assert elapsed < WAKEUP_BUDGET_SEC, (
            f"{subscribers} 个订阅者在 {elapsed:.2f}s 内追平；补查周期是 {FAR_FALLBACK_SEC}s，"
            "只能由提交后唤醒解释"
        )
        for recorder in recorders:
            _assert_complete_and_unique(recorder, watermark)
        return hub.stats().upstream_rounds - before, watermark


async def test_change_waiter_wakes_only_on_state_change() -> None:
    """受理等待者只被状态变化提示唤醒；普通流事件不放大准入复核。"""
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, hint=NullWakeupHint())
    tenant = "tenant-change-waiter"
    conversation_id = uuid.uuid4()
    try:
        async with hub.change_waiter(
            tenant_id=tenant, conversation_id=conversation_id
        ) as waiter:
            await hub.publish(tenant_id=tenant, conversation_id=conversation_id)
            assert await waiter.wait(0.05) is False, "普通事件不得唤醒受理等待者"

            await hub.publish(
                tenant_id=tenant,
                conversation_id=conversation_id,
                state_change=True,
            )
            assert await waiter.wait(0.5) is True

            # 登记后、等待前到达的状态提示同样不能丢。
            waiter.reset()
            await hub.publish(
                tenant_id=tenant,
                conversation_id=conversation_id,
                state_change=True,
            )
            assert await waiter.wait(0.05) is True
    finally:
        await hub.aclose()


async def test_b260_shared_tail_reads_do_not_grow_with_observers(
    tail_tenant: TailTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：同 Run/会话共享上游追尾（观察者不放大查询）+ 提交后唤醒（不轮询空转）。"""
    monkeypatch.setenv("STREAM_DELTA_FLUSH_INTERVAL_MS", "50")
    monkeypatch.setenv("STREAM_DELTA_FLUSH_BYTES", "65536")
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    chunks = ("甲段正文。", "乙段正文。", "丙段正文。")
    try:
        single, watermark = await _measure_shared_rounds(
            tail_tenant, hub, subscribers=1, chunks=chunks
        )
        shared, shared_watermark = await _measure_shared_rounds(
            tail_tenant, hub, subscribers=3, chunks=chunks
        )
    finally:
        await hub.aclose()

    assert single >= 1 and shared >= 1, "共享上游必须真的读过上游"
    assert shared <= single + 3, (
        f"上游读取轮次不得随观察者数量线性放大：1 个订阅者 {single} 轮，3 个 {shared} 轮"
    )
    assert shared < 3 * max(watermark, 1), (
        f"共享读取必须远小于「订阅者×事件数」：{shared} vs 3×{watermark}"
    )
    assert shared_watermark >= len(chunks), "共享追尾不得丢事件"
    assert watermark >= len(chunks)


async def test_b260_tail_wakeup_reads_one_statement_per_page(tail_tenant: TailTenant) -> None:
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2)
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    statements = 0
    engine = get_engine().sync_engine

    def count_reads(
        _conn: Connection,
        _cursor: object,
        _statement: str,
        _parameters: object,
        _context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        nonlocal statements
        if current_stage() == "bg:tail":
            statements += 1

    try:
        async with aclosing(
            hub.tail(tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id)
        ) as tail:
            empty = await asyncio.wait_for(anext(tail), timeout=WAIT_TIMEOUT_SEC)
            assert empty.caught_up and empty.through_seq == 0 and not empty.rows
            seqs = await _append_rows(
                tail_tenant,
                conversation_id,
                run_id,
                [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": text}) for text in ("甲", "乙", "丙")],
            )
            sa.event.listen(engine, "before_cursor_execute", count_reads)
            try:
                await hub.publish(tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id)
                first = await asyncio.wait_for(anext(tail), timeout=WAIT_TIMEOUT_SEC)
                assert statements == 1
                second = await asyncio.wait_for(anext(tail), timeout=WAIT_TIMEOUT_SEC)
                assert statements == 2
            finally:
                sa.event.remove(engine, "before_cursor_execute", count_reads)
    finally:
        await hub.aclose()

    assert tuple(row.seq for row in first.rows) == tuple(seqs[:2])
    assert tuple(row.seq for row in second.rows) == (seqs[-1],)
    assert first.through_seq == second.through_seq == seqs[-1]
    assert not first.caught_up and second.caught_up


async def test_b260_tail_reads_persisted_watermark_and_checks_tenant(tail_tenant: TailTenant) -> None:
    """实际持久行可高于会话计数器，跨租户读应拒绝访问。"""
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    async with get_session_factory()() as session, session.begin():
        session.add(
            CanonicalEvent(
                tenant_id=tail_tenant.tenant_id,
                conversation_id=conversation_id,
                run_id=run_id,
                seq=7,
                event_type=DELTA_STREAM_TYPE,
                stream_type=DELTA_STREAM_TYPE,
                payload_json={"delta": "已提交"},
            )
        )

    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    try:
        for cursor in (0, 6, 7):
            async with aclosing(hub.tail(
                tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id, after_seq=cursor,
            )) as tail:
                batch = await asyncio.wait_for(anext(tail), timeout=WAIT_TIMEOUT_SEC)
                expected = [(7, "已提交")] if cursor < 7 else []
                assert [(row.seq, row.payload_json["delta"]) for row in batch.rows] == expected
                assert batch.caught_up and batch.through_seq == 7

        for cursor in (8, 1 << 63):
            async with aclosing(hub.tail(
                tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id, after_seq=cursor,
            )) as tail:
                with pytest.raises(AppError) as ahead:
                    await asyncio.wait_for(anext(tail), timeout=WAIT_TIMEOUT_SEC)
                assert ahead.value.code == ErrorCode.CURSOR_AHEAD
                assert ahead.value.data == {"after_seq": cursor, "through_seq": 7}

        foreign_tenant = f"other-{uuid.uuid4().hex}"
        async with aclosing(hub.tail(tenant_id=foreign_tenant, conversation_id=conversation_id)) as tail:
            with pytest.raises(AppError) as error:
                await asyncio.wait_for(anext(tail), timeout=WAIT_TIMEOUT_SEC)
        assert error.value.code == ErrorCode.COMMON_NOT_FOUND
    finally:
        await hub.aclose()


async def test_retained_empty_page_retries_from_last_delivered_row(
    tail_tenant: TailTenant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=1)
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "内容"})
    await _append_rows(tail_tenant, conversation_id, run_id, [row] * 2)
    try:
        async with asyncio.timeout(5), aclosing(hub.tail(
            tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id,
        )) as tail:
            first = await anext(tail)
            assert [item.seq for item in first.rows] == [1] and first.through_seq == 2
            await _soft_delete_through(conversation_id, 2)
            original = hub._page_in
            starts: list[int] = []

            async def read_then_advance(
                session: AsyncSession, channel: _Channel, *, after_seq: int,
            ) -> list[CanonicalEventView]:
                page = await original(session, channel, after_seq=after_seq)
                starts.append(after_seq)
                if len(starts) == 1:
                    assert not page
                    await _append_rows(tail_tenant, conversation_id, run_id, [row])
                    await hub._poll_channels()
                return page

            monkeypatch.setattr(hub, "_page_in", read_then_advance)
            following = await anext(tail)
            assert following.caught_up and [item.seq for item in following.rows] == [3]
            assert starts == [1, 1] and hub.stats().upstream_rounds == 3
        await _soft_delete_through(conversation_id, 3)
        async with asyncio.timeout(5), aclosing(hub.tail(
            tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id, after_seq=1,
        )) as tail:
            empty = await anext(tail)
            assert not empty.caught_up and empty.through_seq == 3 and not empty.rows
            channel = hub._channels[tail_tenant.tenant_id, conversation_id]
            assert channel.read_seq == channel.subscribers[0].cursor == 1
            assert hub.stats().upstream_rounds == 4
    finally:
        await hub.aclose()


async def test_earlier_subscriber_backfills_while_the_shared_window_advances(
    tail_tenant: TailTenant,
) -> None:
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2, window_rows=2)
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "内容"})
    await _append_rows(tail_tenant, conversation_id, run_id, [row] * 6)
    gate = asyncio.Event()
    latest = TailRecorder(hub, tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id, after_seq=4)
    try:
        await latest.wait_caught_up()
        assert latest.seqs == [5, 6] and hub.stats().upstream_rounds == 1
        earlier = TailRecorder(
            hub, tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id, gate=gate,
        )
        try:
            await earlier.wait_rows(2)
            assert earlier.seqs == [1, 2] and earlier.lagged_batches == 1
            await _append_rows(tail_tenant, conversation_id, run_id, [row] * 4)
            await hub.publish(tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id)
            await latest.wait_through_seq(10)
            gate.set()
            await earlier.wait_through_seq(10)
            assert latest.seqs == list(range(5, 11))
            _assert_complete_and_unique(earlier, 10)
        finally:
            await earlier.close()
    finally:
        await latest.close()
        await hub.aclose()


# --------------------------------------------------------------------------- #
# 场景 2：断线重连按水位补拉缺失区间
# --------------------------------------------------------------------------- #


async def test_b260_reconnect_backfills_missing_interval_without_loss_or_duplication(
    tail_tenant: TailTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：断线后按水位补拉缺失区间——不丢、不重、不跳号。"""
    monkeypatch.setenv("STREAM_DELTA_FLUSH_INTERVAL_MS", "50")
    monkeypatch.setenv("STREAM_DELTA_FLUSH_BYTES", "65536")
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    script = ModelProbeScript(chunks=("第一段正文。", "第二段正文。"), hold_after=1)
    try:
        async with model_probe(script) as base_url, started_run(
            tail_tenant, base_url, hub=hub, release=script.release
        ) as running:
            first = TailRecorder(
                hub,
                tenant_id=tail_tenant.tenant_id,
                conversation_id=running.conversation_id,
                after_seq=0,
            )
            try:
                await first.wait_caught_up()
                await _wait_delta_committed(
                    [first], hub, tail_tenant, running.conversation_id, running.run_id
                )
                assert script.sent == 1, "断线前模型只发过第一块"
                applied = first.rows[-1].seq
                assert applied >= 1
            finally:
                await first.close()  # 断线：订阅者停止消费（连接关闭）

            script.release.set()  # 断线期间继续提交（无人订阅）
            await _drain_run(running.start)
            await _wait_run_terminal(running.run_id)
            watermark = await _watermark(hub, tail_tenant, running.conversation_id)
            assert watermark > applied, "断线期间确实有新事件提交"

            resumed = TailRecorder(
                hub,
                tenant_id=tail_tenant.tenant_id,
                conversation_id=running.conversation_id,
                after_seq=applied,
            )
            try:
                await resumed.wait_rows(watermark - applied)
                await _wait_all_caught_up(
                    [resumed], hub, tail_tenant, running.conversation_id
                )
                resumed_rows = list(resumed.rows)
            finally:
                await resumed.close()
    finally:
        await hub.aclose()

    assert resumed_rows[0].seq == applied + 1, "重连从已应用游标之后开始，不重复已确认行"
    assert [row.seq for row in resumed_rows] == list(range(applied + 1, watermark + 1))
    assert first.seqs == list(range(1, applied + 1))
    assert first.seqs + [row.seq for row in resumed_rows] == list(range(1, watermark + 1)), (
        "两段拼接恰好覆盖 {1..水位}：不丢不重"
    )


# --------------------------------------------------------------------------- #
# 场景 3：Redis hint 故障退化 + 真实跨进程唤醒
# --------------------------------------------------------------------------- #


async def test_b260_hint_failure_keeps_writes_and_local_wakeup(
    tail_tenant: TailTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：Redis 仅 hint——不可达时写入路径与本地唤醒不受影响，降级显式可见。"""
    monkeypatch.setenv("STREAM_DELTA_FLUSH_INTERVAL_MS", "50")
    monkeypatch.setenv("STREAM_DELTA_FLUSH_BYTES", "65536")
    hub = EventTailHub(
        fallback_poll_sec=NEAR_FALLBACK_SEC, hint=RedisWakeupHint("redis://127.0.0.1:1/0")
    )
    script = ModelProbeScript(chunks=("退化一。", "退化二。"))
    try:
        async with model_probe(script) as base_url, started_run(
            tail_tenant, base_url, hub=hub
        ) as running:
            recorder = TailRecorder(
                hub,
                tenant_id=tail_tenant.tenant_id,
                conversation_id=running.conversation_id,
                after_seq=0,
            )
            try:
                await recorder.wait_caught_up()
                await _drain_run(running.start)
                await _wait_run_terminal(running.run_id)
                watermark = await _wait_all_caught_up(
                    [recorder], hub, tail_tenant, running.conversation_id
                )
                _assert_complete_and_unique(recorder, watermark)
            finally:
                await recorder.close()
    finally:
        await hub.aclose()

    stats = hub.stats()
    assert stats.hint_degraded, "Redis 不可达必须显式降级（可观测），不是静默丢弃唤醒"
    assert stats.hint_failures >= 1, "降级必须有失败计数（可观测）"
    assert stats.wakeups >= 1, "hint 故障不得让本进程内的提交后唤醒失效"


async def test_b260_lost_hint_falls_back_to_bounded_pg_catch_up(
    tail_tenant: TailTenant,
) -> None:
    """契约：唤醒提示丢失（写入方未发布/跨进程提示未达）时按 PG 有界补查继续投递。"""
    hub = EventTailHub(
        fallback_poll_sec=NEAR_FALLBACK_SEC, hint=RedisWakeupHint("redis://127.0.0.1:1/0")
    )
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    recorder = TailRecorder(
        hub,
        tenant_id=tail_tenant.tenant_id,
        conversation_id=conversation_id,
        after_seq=0,
    )
    try:
        await recorder.wait_caught_up()  # 空会话追平并注册等待
        started = time.monotonic()
        # 提示整体丢失：只提交事实，不发布任何唤醒（等价写入方在别的进程且提示未达）。
        seqs = await _append_rows(
            tail_tenant,
            conversation_id,
            run_id,
            [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "无提示提交。", "reply_generation": 0})],
        )
        await recorder.wait_through_seq(seqs[-1])
        elapsed = time.monotonic() - started
    finally:
        await recorder.close()
        await hub.aclose()

    assert recorder.seqs == seqs, "补查拿到的是已提交事实"
    assert hub.stats().fallback_polls >= 1, "退化路径必须真的走过超时补查"
    assert hub.stats().hint_degraded, "不可达的 hint 必须显式降级"
    assert elapsed < WAKEUP_BUDGET_SEC, (
        f"提示丢失后仍必须在有界补查预算内投递（{elapsed:.2f}s）"
    )


@pytest.fixture
def redis_hint_channel(monkeypatch: pytest.MonkeyPatch) -> str:
    # Redis Pub/Sub 跨逻辑库共享频道，按用例隔离订阅就绪检查和回传顺序。
    channel = f"{event_tail_hub.WAKEUP_CHANNEL}:{uuid.uuid4().hex}"
    monkeypatch.setattr(event_tail_hub, "WAKEUP_CHANNEL", channel)
    return channel


async def _wait_for_redis_subscription(url: str, channel: str) -> None:
    from redis.asyncio import Redis

    async with Redis.from_url(url, decode_responses=True) as client:

        async def subscribed() -> bool:
            counts = await client.pubsub_numsub(channel)
            return any(int(count) > 0 for _, count in counts)

        await _wait_until(subscribed, what="真实 Redis 订阅已就绪")


class _DelayedRedisHint(RedisWakeupHint):
    """收到真实广播后等测试放行，等监听端消费完才返回。"""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self._release = asyncio.Event()
        self._handled = asyncio.Event()

    async def listen(self) -> AsyncIterator[str]:
        async with aclosing(super().listen()) as messages:
            async for payload in messages:
                await self._release.wait()
                self._release.clear()
                yield payload
                self._handled.set()

    async def deliver_next(self) -> None:
        self._handled.clear()
        self._release.set()
        await asyncio.wait_for(self._handled.wait(), WAKEUP_BUDGET_SEC)


async def test_redis_hint_rejects_invalid_and_unrelated_messages(
    async_tool_datastore: dict[str, str],
    redis_hint_channel: str,
) -> None:
    url = async_tool_datastore["redis_url"]
    hint = _DelayedRedisHint(url)
    hub = EventTailHub(hint=hint)
    peer = EventTailHub(hint=RedisWakeupHint(url))
    tenant_id = "tail|tenant"
    conversation_id = uuid.uuid4()
    async with (
        aclosing(hub),
        aclosing(peer),
        hub.change_waiter(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
        ) as waiter,
    ):
        await _wait_for_redis_subscription(url, redis_hint_channel)
        await hint.publish(f"{tenant_id}|{conversation_id}|1|invalid")
        await hint.deliver_next()
        assert not await waiter.wait(0)
        await hint.publish(f"{tenant_id}|{conversation_id}|invalid|{uuid.uuid4().hex}")
        await hint.deliver_next()
        assert not await waiter.wait(0)
        await peer.publish(tenant_id="tenant", conversation_id=conversation_id, state_change=True)
        await hint.deliver_next()
        assert not await waiter.wait(0)
        await peer.publish(tenant_id=tenant_id, conversation_id=conversation_id, state_change=True)
        await hint.deliver_next()
        assert await waiter.wait(0)
        assert not hub.stats().hint_failures


async def test_local_redis_echo_after_read_does_not_wake_again(
    tail_tenant: TailTenant, async_tool_datastore: dict[str, str], redis_hint_channel: str
) -> None:
    """先追平 PG，再放行 Redis 回传。下一次真实提交仍应立即唤醒。"""
    url = async_tool_datastore["redis_url"]
    hint = _DelayedRedisHint(url)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, hint=hint)
    tenant_id = tail_tenant.tenant_id
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    async with (
        aclosing(hub),
        hub.change_waiter(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
        ) as waiter,
    ):
        recorder = TailRecorder(hub, tenant_id=tenant_id, conversation_id=conversation_id)
        try:
            await recorder.wait_caught_up()
            await _wait_for_redis_subscription(url, redis_hint_channel)
            baseline = hub.stats()
            expected: list[int] = []
            for i, state_change in enumerate((True, False), start=1):
                expected.extend(
                    await _append_rows(
                        tail_tenant,
                        conversation_id,
                        run_id,
                        [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": str(i)})],
                    )
                )
                await hub.publish(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    state_change=state_change,
                )
                await recorder.wait_rows(i, timeout=WAKEUP_BUDGET_SEC)
                assert await waiter.wait(0) is state_change
                waiter.reset()
                await hint.deliver_next()
                assert not await waiter.wait(0)
                assert hub.stats().wakeups == baseline.wakeups + i
                assert hub.stats().upstream_rounds == baseline.upstream_rounds + i
                assert recorder.seqs == expected
        finally:
            await recorder.close()


async def test_b260_redis_hint_wakes_subscriber_published_from_another_connection(
    tail_tenant: TailTenant, async_tool_datastore: dict[str, str], redis_hint_channel: str
) -> None:
    """同进程的另一 Hub 通过独立连接发送提示，普通事件只唤醒流。"""
    url = async_tool_datastore["redis_url"]
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, hint=RedisWakeupHint(url))
    peer = EventTailHub(hint=RedisWakeupHint(url))
    tenant_id = tail_tenant.tenant_id
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    async with (
        aclosing(hub),
        aclosing(peer),
        hub.change_waiter(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
        ) as waiter,
    ):
        recorder = TailRecorder(hub, tenant_id=tenant_id, conversation_id=conversation_id)
        try:
            await recorder.wait_caught_up()
            await _wait_for_redis_subscription(url, redis_hint_channel)
            seqs = await _append_rows(
                tail_tenant,
                conversation_id,
                run_id,
                [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "远端提交", "reply_generation": 0})],
            )
            await peer.publish(tenant_id=tenant_id, conversation_id=conversation_id)
            await recorder.wait_rows(len(seqs), timeout=WAKEUP_BUDGET_SEC)
            assert recorder.seqs == seqs
            assert not await waiter.wait(0)
            await peer.publish(tenant_id=tenant_id, conversation_id=conversation_id, state_change=True)
            assert await waiter.wait(WAKEUP_BUDGET_SEC)
            assert not hub.stats().fallback_polls
        finally:
            await recorder.close()


# --------------------------------------------------------------------------- #
# 场景 4：退出 session 才 yield + 心跳不推进业务游标
# --------------------------------------------------------------------------- #


async def test_b260_yields_outside_session_so_slow_subscriber_holds_no_connection(
    tail_tenant: TailTenant,
) -> None:
    """契约：退出读取事务后才 yield——慢消费者暂停时生成器悬停在 yield，不占数据库连接。"""
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    await _append_rows(
        tail_tenant,
        conversation_id,
        run_id,
        [
            ("USER_MESSAGE", None, {"text": "在吗"}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "在的。", "reply_generation": 0}),
        ],
    )
    baseline = _checked_out_connections()
    gate = asyncio.Event()
    recorder = TailRecorder(
        hub,
        tenant_id=tail_tenant.tenant_id,
        conversation_id=conversation_id,
        after_seq=0,
        gate=gate,
    )
    try:
        await recorder.wait_rows(2)
        await asyncio.sleep(0.1)  # 让 pump 停在闸门上（消费者暂停）
        paused = _checked_out_connections()
        await _append_rows(
            tail_tenant,
            conversation_id,
            run_id,
            [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "继续。", "reply_generation": 0})],
        )
        await hub.publish(tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id)
        paused_after_commit = _checked_out_connections()
        gate.set()
        await recorder.wait_rows(3)
    finally:
        await recorder.close()
        await hub.aclose()

    assert baseline == 0, f"用例自身不得占连接（基线 {baseline}）"
    assert paused == baseline, f"yield 前必须已归还连接：暂停时 {paused}"
    assert paused_after_commit == baseline, (
        f"暂停期间提交/唤醒也不得占连接：{paused_after_commit}"
    )
    assert recorder.seqs == [1, 2, 3], "恢复消费能拿到暂停期间新提交的行，且不跳号"


async def test_b260_slow_subscriber_rebuilds_from_persisted_watermark(
    tail_tenant: TailTenant,
) -> None:
    """契约：共享窗口有界——慢消费者被淘汰后按持久水位补查重建，不丢不重（降级可见）。"""
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2, window_rows=2)
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    await _append_rows(
        tail_tenant,
        conversation_id,
        run_id,
        [
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": f"第{index}段。", "reply_generation": 0})
            for index in range(1, 7)
        ],
    )
    gate = asyncio.Event()
    slow = TailRecorder(
        hub,
        tenant_id=tail_tenant.tenant_id,
        conversation_id=conversation_id,
        after_seq=0,
        gate=gate,
    )
    fast = TailRecorder(
        hub,
        tenant_id=tail_tenant.tenant_id,
        conversation_id=conversation_id,
        after_seq=0,
    )
    try:
        await slow.wait_rows(1)
        await asyncio.sleep(0.1)  # 慢消费者停在闸门上（不再请求下一批）
        await fast.wait_rows(6)  # 快消费者把共享窗口推过慢消费者的游标
        await _wait_all_caught_up([fast], hub, tail_tenant, conversation_id)
        gate.set()
        await slow.wait_rows(6)
        await _wait_all_caught_up([slow], hub, tail_tenant, conversation_id)
    finally:
        await slow.close()
        await fast.close()
        await hub.aclose()

    assert slow.lagged_batches >= 1, "窗口淘汰后必须走按水位补查的重建路径（可观测）"
    assert slow.seqs == list(range(1, 7)), f"重建后不丢不重：{slow.seqs}"
    assert fast.seqs == list(range(1, 7))


async def test_b260_heartbeat_does_not_advance_business_cursor(
    tail_tenant: TailTenant,
) -> None:
    """契约：心跳不推进业务游标——心跳帧与业务序号无关，后续行仍连续。"""
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    await _append_rows(
        tail_tenant,
        conversation_id,
        run_id,
        [
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "第一段。", "reply_generation": 0}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "第二段。", "reply_generation": 0}),
        ],
    )
    service, session, supervisor = _run_service(
        tail_tenant, hub, base_url="http://127.0.0.1:9/v1"
    )
    frames: list[str] = []

    async def pump(frames_in: AsyncIterator[str]) -> None:
        async for frame in frames_in:
            frames.append(frame)

    try:
        tail = await service.tail_run_events(run_id, tail_tenant.tenant_id, after_seq=0)
        task = asyncio.create_task(
            pump(iter_sse_frames(tail.events, run_id=run_id, heartbeat_sec=0.05))
        )
        try:
            await _wait_for(
                lambda: _business_seqs(frames) == [1, 2],
                what="心跳期间先追平已提交行",
            )
            await _wait_for(
                lambda: sum(1 for frame in frames if frame == HEARTBEAT_FRAME) >= 2,
                what="长连接上真实出现心跳帧",
            )
            assert _business_seqs(frames) == [1, 2], "心跳不得推进业务游标"

            await _append_rows(
                tail_tenant,
                conversation_id,
                run_id,
                [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "第二段。", "reply_generation": 0})],
            )
            await hub.publish(tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id)
            await _wait_for(
                lambda: _business_seqs(frames) == [1, 2, 3],
                what="心跳之后按连续 seq 送出后续行",
            )
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()

    assert _business_seqs(frames) == [1, 2, 3], "心跳不推进游标：后续 seq 连续，无跳号"


def _business_seqs(frames: list[str]) -> list[int]:
    """从真实 SSE 帧里取业务序号（心跳帧没有 data，不参与业务游标）。"""
    seqs: list[int] = []
    for frame in frames:
        for line in frame.splitlines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[len("data:") :].lstrip())
            seqs.append(int(payload["seq"]))
    return seqs


# --------------------------------------------------------------------------- #
# 场景 5：过滤跳号 / 重复 seq / checkpoint / 游标分型
# --------------------------------------------------------------------------- #


async def _assert_single_run_scan(statement: str, params: tuple[object, ...]) -> None:
    async with get_engine().connect() as connection:
        result = await connection.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, params)
        nodes = [result.scalar_one()[0]["Plan"]]
    loops: list[int] = []
    while nodes:
        node = nodes.pop()
        if node.get("Relation Name") == "run_record":
            loops.append(node["Actual Loops"])
        nodes.extend(node.get("Plans", []))
    assert loops == [1], "同租户的其他会话不能导致重复扫描 Run"


async def test_open_run_stream_reads_scope_and_bounds_once(tail_tenant: TailTenant) -> None:
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    async with get_session_factory()() as db, db.begin():
        sibling = dict(
            tenant_id=tail_tenant.tenant_id, user_id=tail_tenant.user_id, agent_id=tail_tenant.agent_id,
        )
        await db.execute(sa.insert(Conversation).values([sibling] * 26))
    hub = EventTailHub()
    service, session, supervisor = _run_service(tail_tenant, hub, base_url="http://127.0.0.1:9/v1")
    engine = get_engine().sync_engine
    checkouts = 0
    statements: list[tuple[str, tuple[object, ...]]] = []

    def checkout(*_args: object) -> None:
        nonlocal checkouts
        checkouts += 1

    def capture(
        _conn: Connection, _cursor: object, statement: str, params: tuple[object, ...], *_args: object
    ) -> None:
        statements.append((statement, params))

    sa.event.listen(engine, "checkout", checkout)
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        tail = await service.tail_run_events(run_id, tail_tenant.tenant_id)
        assert (tail.run_id, tail.conversation_id) == (run_id, conversation_id)
        assert tail.resumed and tail.status is RunStatus.RUNNING
        assert len(statements) == checkouts == 1
        statement, params = statements[0]
        assert "input_text" not in statement and "payload_json" not in statement
        assert _checked_out_connections() == 0
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
        sa.event.remove(engine, "checkout", checkout)
        await supervisor.close()
        await session.close()
        await hub.aclose()
    await _assert_single_run_scan(statement, params)


async def test_run_cursor_uses_whole_live_conversation(tail_tenant: TailTenant) -> None:
    tenant = tail_tenant.tenant_id
    conversation, first = await _seed_conversation(tail_tenant, status="COMPLETED")
    _, run_id = await _seed_conversation(tail_tenant, conversation_id=conversation)
    await _append_rows(tail_tenant, conversation, first, [("USER_MESSAGE", None, {})])
    await _soft_delete_through(conversation, 1)
    # 其它 Run 的内部行可能晚于会话计数器，两端都应按未删的持久行校验。
    async with get_session_factory()() as session, session.begin():
        session.add(
            CanonicalEvent(
                tenant_id=tenant, conversation_id=conversation, run_id=first,
                seq=7, event_type="USER_MESSAGE", payload_json={},
            )
        )
    hub = EventTailHub()
    try:
        scope = await hub.check_run_cursor(tenant_id=tenant, run_id=run_id, after_seq=6)
        assert scope == (conversation, RunStatus.RUNNING)
        with pytest.raises(AppError) as ahead:
            await hub.check_run_cursor(tenant_id=tenant, run_id=run_id, after_seq=1 << 63)
        assert ahead.value.code == ErrorCode.CURSOR_AHEAD
        assert ahead.value.data == {"after_seq": 1 << 63, "through_seq": 7}
        with pytest.raises(AppError) as expired:
            await hub.check_run_cursor(tenant_id=tenant, run_id=run_id, after_seq=0)
        assert expired.value.code == ErrorCode.CURSOR_EXPIRED
        assert expired.value.data == {"after_seq": 0, "earliest_seq": 7}
        assert hub.stats().cursor_ahead == hub.stats().cursor_expired == 1
        await _soft_delete_through(conversation, 7)
        await hub.check_run_cursor(tenant_id=tenant, run_id=run_id, after_seq=1)
        with pytest.raises(AppError) as foreign:
            await hub.check_run_cursor(tenant_id="foreign", run_id=run_id, after_seq=0)
        assert foreign.value.code == ErrorCode.COMMON_NOT_FOUND
        async with get_session_factory()() as session, session.begin():
            await session.execute(sa.update(RunRecord).where(RunRecord.id == first).values(is_deleted=True))
        with pytest.raises(AppError) as deleted_run:
            await hub.check_run_cursor(tenant_id=tenant, run_id=first, after_seq=0)
        assert deleted_run.value.code == ErrorCode.COMMON_NOT_FOUND
        async with get_session_factory()() as session, session.begin():
            await session.execute(
                sa.update(Conversation).where(Conversation.id == conversation).values(is_deleted=True)
            )
        with pytest.raises(AppError) as deleted_conversation:
            await hub.check_run_cursor(tenant_id=tenant, run_id=run_id, after_seq=0)
        assert deleted_conversation.value.code == ErrorCode.COMMON_NOT_FOUND
    finally:
        await hub.aclose()


async def test_b06_filtered_gaps_duplicate_cursor_and_checkpoint_are_distinct(
    tail_tenant: TailTenant,
) -> None:
    """契约：过滤跳号合法、重复 seq 不重投、checkpoint 只回真实水位、超前/过期分别处理。"""
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    conversation_id, run_id = await _seed_conversation(tail_tenant)
    await _append_rows(
        tail_tenant,
        conversation_id,
        run_id,
        [
            ("USER_MESSAGE", None, {"text": "提问"}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "公开一。", "reply_generation": 0}),
            ("MODEL_CALL_STARTED", INTERNAL_STREAM_TYPE, {"attempt": 1}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "公开二。", "reply_generation": 0}),
            ("TOOL_CALL", "tool.completed", {"tool": "internal"}),
            ("ASSISTANT_MESSAGE", None, {"text": "公开一。公开二。"}),
        ],
    )
    try:
        watermark = await _watermark(hub, tail_tenant, conversation_id)
        assert watermark == 6

        # 过滤跳号：内部事件被公开投影过滤 → 公开 seq 允许不连续，但**不是**游标过期。
        recorder = TailRecorder(
            hub,
            tenant_id=tail_tenant.tenant_id,
            conversation_id=conversation_id,
            after_seq=0,
        )
        try:
            await recorder.wait_rows(6)
        finally:
            await recorder.close()
        public_seqs = [
            row.seq
            for row in recorder.rows
            if project_public_stream_event(row, {}) is not None
        ]
        assert public_seqs == [2, 4], f"过滤后的公开序号允许跳号：{public_seqs}"
        assert recorder.seqs == list(range(1, 7)), "追尾仍按 seq 连续覆盖全部 canonical 行"

        # 重复 seq：游标是排他的——`seq <= 游标` 一律不重复产出。
        replay = TailRecorder(
            hub,
            tenant_id=tail_tenant.tenant_id,
            conversation_id=conversation_id,
            after_seq=public_seqs[-1],
        )
        try:
            await replay.wait_caught_up()
            assert replay.seqs == [5, 6], f"游标之后才产出（不含游标本身）：{replay.seqs}"
        finally:
            await replay.close()

        # checkpoint：只回真实持久水位，不另分配 canonical seq。
        rows_before = await _canonical_row_count(conversation_id)
        checkpoint = await hub.checkpoint(
            tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id
        )
        assert checkpoint == watermark == 6, "checkpoint 必须是真实持久水位"
        assert await _canonical_row_count(conversation_id) == rows_before, (
            "取 checkpoint 不得分配新 canonical seq"
        )

        # 超前游标：显式 CURSOR_AHEAD（不静默夹取）。
        with pytest.raises(AppError) as ahead:
            await hub.check_cursor(
                tenant_id=tail_tenant.tenant_id,
                conversation_id=conversation_id,
                after_seq=checkpoint + 1,
            )
        assert ahead.value.code == ErrorCode.CURSOR_AHEAD
        assert hub.stats().cursor_ahead >= 1

        # 过滤跳号（未过期）不是游标过期：游标停在跳号之前仍可续跟。
        await hub.check_cursor(
            tenant_id=tail_tenant.tenant_id,
            conversation_id=conversation_id,
            after_seq=3,
        )

        # 已过期游标：最早可用行被保留策略淘汰 → 显式 CURSOR_EXPIRED（带上最早可用水位）。
        await _soft_delete_through(conversation_id, 3)
        with pytest.raises(AppError) as expired:
            await hub.check_cursor(
                tenant_id=tail_tenant.tenant_id,
                conversation_id=conversation_id,
                after_seq=0,
            )
        assert expired.value.code == ErrorCode.CURSOR_EXPIRED
        assert expired.value.data["earliest_seq"] == 4
        await hub.check_cursor(
            tenant_id=tail_tenant.tenant_id,
            conversation_id=conversation_id,
            after_seq=3,
        )
    finally:
        await hub.aclose()


# --------------------------------------------------------------------------- #
# 场景 6：重建快照不混 Run + 终态不先于最后持久正文
# --------------------------------------------------------------------------- #


async def test_b06_rebuilt_stream_keeps_runs_separate_and_terminal_after_body(
    tail_tenant: TailTenant,
) -> None:
    """契约：Run 作用域不混 Run；终态排在全部已持久正文之后（含 Reaper 合成终态）。"""
    # 本用例只验证追尾的 Run 作用域与终态顺序：Reaper 路径不带提交后唤醒，用有界补查的
    # 节拍把"缺终态行时按 Run 记录合成终态"在预算内取回（生产补查周期是 5s）。
    hub = EventTailHub(fallback_poll_sec=NEAR_FALLBACK_SEC)
    conversation_id, first_run = await _seed_conversation(tail_tenant, status="COMPLETED")
    await _append_rows(
        tail_tenant,
        conversation_id,
        first_run,
        [
            ("USER_MESSAGE", None, {"text": "第一轮"}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "第一轮正文。", "reply_generation": 0}),
            ("RUN_COMPLETED", "run.completed", {"status": "COMPLETED", "final_text": "第一轮正文。"}),
        ],
    )
    _, second_run = await _seed_conversation(
        tail_tenant, status="RUNNING", conversation_id=conversation_id
    )
    second_seqs = await _append_rows(
        tail_tenant,
        conversation_id,
        second_run,
        [
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "第二轮一。", "reply_generation": 0}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "第二轮二。", "reply_generation": 0}),
        ],
    )
    service, session, supervisor = _run_service(
        tail_tenant, hub, base_url="http://127.0.0.1:9/v1"
    )
    try:
        # 重建快照不混 Run：追第二轮只出第二轮的行（首轮正文不得混入）。
        second_tail = await service.tail_run_events(
            second_run, tail_tenant.tenant_id, after_seq=0
        )
        second_events = await _collect_events(second_tail.events, limit=len(second_seqs))
        assert [event.seq for event in second_events] == second_seqs
        assert all(event.type != "run.completed" for event in second_events)

        # 终态不先于最后持久正文：首轮终态行 seq 大于全部正文行，且之后没有本 Run 正文。
        first_tail = await service.tail_run_events(first_run, tail_tenant.tenant_id, after_seq=0)
        first_events = await asyncio.wait_for(_drain_run(first_tail), timeout=WAIT_TIMEOUT_SEC)
        terminal_seq = first_events[-1].seq
        assert terminal_seq is not None
        assert first_events[-1].type == "run.completed"
        assert terminal_seq == max(event.seq or 0 for event in first_events)
        async with get_session_factory()() as db:
            late_body = await db.scalar(
                sa.select(sa.func.count())
                .select_from(CanonicalEvent)
                .where(
                    CanonicalEvent.run_id == first_run,
                    CanonicalEvent.seq > terminal_seq,
                    CanonicalEvent.is_deleted.is_(False),
                )
            )
        assert late_body == 0, "终态之后不得再出现本 Run 的已持久正文"

        # Reaper 路径：Run 行已终态、没有终态行 → 合成终态仍在全部已持久正文之后。
        await _append_rows(
            tail_tenant,
            conversation_id,
            second_run,
            [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "崩溃前正文。", "reply_generation": 0})],
        )
        await _set_run_status(second_run, str(RunStatus.FAILED))
        await hub.publish(tenant_id=tail_tenant.tenant_id, conversation_id=conversation_id)
        crashed_tail = await service.tail_run_events(
            second_run, tail_tenant.tenant_id, after_seq=0
        )
        crashed_events = await asyncio.wait_for(
            _drain_run(crashed_tail), timeout=WAIT_TIMEOUT_SEC
        )
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()

    body_seqs = [event.seq or 0 for event in crashed_events if event.type == DELTA_STREAM_TYPE]
    terminal = crashed_events[-1]
    assert body_seqs, "崩溃前已提交的正文必须全部先送达"
    assert terminal.type == "run.failed", f"缺终态行时按 Run 记录合成终态：{terminal.type}"
    assert (terminal.seq or 0) >= max(body_seqs), "合成终态不得先于最后持久正文"


async def test_missing_terminal_drains_later_page_for_each_run_subscriber(
    tail_tenant: TailTenant,
) -> None:
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2)
    cid, rid = await _seed_conversation(tail_tenant)
    await _append_rows(
        tail_tenant,
        cid,
        rid,
        [
            ("USER_MESSAGE", None, {}),
            ("INTERNAL", None, {}),
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "最后一段"}),
        ],
    )
    await _set_run_status(rid, "FAILED")
    service, session, supervisor = _run_service(tail_tenant, hub, base_url="http://127.0.0.1:9/v1")
    try:
        starts = [
            await service.tail_run_events(rid, tail_tenant.tenant_id, after_seq=cursor) for cursor in (0, 2)
        ]
        async with asyncio.timeout(WAKEUP_BUDGET_SEC):
            results = await asyncio.gather(*(_drain_run(start) for start in starts))
        for events in results:
            assert [(e.type, e.seq) for e in events] == [(DELTA_STREAM_TYPE, 3), ("run.failed", 3)]
            assert events[-1].data["error_code"] == "RUN_ABANDONED"
        assert hub.stats().fallback_polls == 0
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()


async def test_confirmed_terminal_cursor_closes_without_replay_or_poll(tail_tenant: TailTenant) -> None:
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    cid, rid = await _seed_conversation(tail_tenant, status="COMPLETED")
    await _append_rows(tail_tenant, cid, rid, [("RUN_COMPLETED", "run.completed", {"final_text": "a"})])
    _, other = await _seed_conversation(tail_tenant, conversation_id=cid)
    await _append_rows(tail_tenant, cid, other, [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "b"})])
    service, session, supervisor = _run_service(tail_tenant, hub, base_url="http://127.0.0.1:9/v1")
    try:
        async with asyncio.timeout(WAKEUP_BUDGET_SEC):
            for cursor in (1, 2):
                start = await service.tail_run_events(rid, tail_tenant.tenant_id, after_seq=cursor)
                assert await _drain_run(start) == []
        assert hub.stats().fallback_polls == 0
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()


@pytest.mark.parametrize("persist_terminal", [False, True])
async def test_tail_rechecks_events_committed_after_page_without_hint(
    tail_tenant: TailTenant,
    monkeypatch: pytest.MonkeyPatch,
    persist_terminal: bool,
) -> None:
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    cid, rid = await _seed_conversation(tail_tenant)
    await _append_rows(tail_tenant, cid, rid, [("USER_MESSAGE", None, {})])
    query_states = hub._query_run_states

    async def commit_before_state_read(
        watched: dict[str, set[uuid.UUID]],
    ) -> dict[tuple[str, uuid.UUID], str]:
        assert hub.stats().pages_read == 1
        rows: list[tuple[str, str | None, dict[str, Any]]] = [
            (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "事务提交在读页之后"}),
        ]
        if persist_terminal:
            rows.append(("RUN_FAILED", "run.failed", {"error_code": "PERSISTED"}))
        await _append_rows(tail_tenant, cid, rid, rows)
        await _set_run_status(rid, "FAILED")
        return await query_states(watched)

    monkeypatch.setattr(hub, "_query_run_states", commit_before_state_read)
    service, session, supervisor = _run_service(tail_tenant, hub, base_url="http://127.0.0.1:9/v1")
    try:
        start = await service.tail_run_events(rid, tail_tenant.tenant_id, after_seq=0)
        events = await asyncio.wait_for(_drain_run(start), timeout=WAKEUP_BUDGET_SEC)
        assert [(e.type, e.seq) for e in events] == [
            (DELTA_STREAM_TYPE, 2),
            ("run.failed", 3 if persist_terminal else 2),
        ]
        assert events[-1].data["error_code"] == ("PERSISTED" if persist_terminal else "RUN_ABANDONED")
        assert hub.stats().fallback_polls == 0
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()


@pytest.mark.parametrize("cursor", [2, 4])
async def test_latest_subscriber_keeps_hint_while_shared_reader_catches_up(
    tail_tenant: TailTenant, cursor: int,
) -> None:
    cid, rid = await _seed_conversation(tail_tenant)
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "正文"})
    await _append_rows(tail_tenant, cid, rid, [row] * 4)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=1)
    async with (
        asyncio.timeout(WAKEUP_BUDGET_SEC),
        aclosing(hub),
        aclosing(hub.tail(tenant_id=tail_tenant.tenant_id, conversation_id=cid)) as early,
        aclosing(hub.tail(tenant_id=tail_tenant.tenant_id, conversation_id=cid, after_seq=cursor)) as latest,
    ):
        assert [r.seq for r in (await anext(early)).rows] == [1]
        first = await anext(latest)
        assert first.caught_up == (cursor == 4)
        seen = [r.seq for r in first.rows]
        await early.aclose()
        await _append_rows(tail_tenant, cid, rid, [row])
        await hub.publish(tenant_id=tail_tenant.tenant_id, conversation_id=cid)
        async for batch in latest:
            seen.extend(r.seq for r in batch.rows)
            if batch.caught_up:
                assert batch.through_seq == 5
                break
        else:
            pytest.fail("高游标订阅未收到已提交正文")
        assert seen == list(range(cursor + 1, 6))
        assert hub.stats().fallback_polls == 0


async def test_new_cursor_joins_shared_read_started_before_publish(
    tail_tenant: TailTenant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = tail_tenant.tenant_id
    cid, rid = await _seed_conversation(tail_tenant)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    read, resume = asyncio.Event(), asyncio.Event()
    original = hub._page_with_watermark_in

    async def pause_first_read(
        session: AsyncSession, channel: _Channel, *, after_seq: int,
    ) -> tuple[int, list[CanonicalEventView]]:
        result = await original(session, channel, after_seq=after_seq)
        if not read.is_set():
            read.set()
            await resume.wait()
        return result

    monkeypatch.setattr(hub, "_page_with_watermark_in", pause_first_read)
    async with (
        asyncio.timeout(WAKEUP_BUDGET_SEC), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as early,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=1)) as latest,
        asyncio.TaskGroup() as tasks,
    ):
        before = tasks.create_task(anext(early))
        await read.wait()
        row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "正文"})
        await _append_rows(tail_tenant, cid, rid, [row])
        await hub.publish(tenant_id=tid, conversation_id=cid)
        joined = tasks.create_task(anext(latest))
        await asyncio.sleep(0)
        assert len(hub._channels[tid, cid].subscribers) == 2
        resume.set()
        assert not (await before).rows
        batch = await joined
        assert not batch.rows and batch.caught_up and batch.through_seq == 1
        assert [r.seq for r in (await anext(early)).rows] == [1]
        assert hub.stats().fallback_polls == 0


async def test_two_evictions_while_rebuilding_preserve_every_sequence(
    tail_tenant: TailTenant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = tail_tenant.tenant_id
    cid, rid = await _seed_conversation(tail_tenant)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2, window_rows=2)
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "追加"})
    reading, resume = asyncio.Event(), asyncio.Event()
    read_page = hub._page_in

    async def pause_rebuild(
        session: AsyncSession, channel: _Channel, *, after_seq: int, through_seq: int | None = None,
    ) -> list[CanonicalEventView]:
        result = await read_page(session, channel, after_seq=after_seq, through_seq=through_seq)
        if after_seq == 2 and through_seq is not None:
            reading.set()
            await resume.wait()
        return result

    monkeypatch.setattr(hub, "_page_in", pause_rebuild)
    await _append_rows(tail_tenant, cid, rid, [row] * 6)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as slow,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as fast,
        asyncio.TaskGroup() as tasks,
    ):
        first, other = await asyncio.gather(anext(slow), anext(fast))
        assert first == other and [r.seq for r in first.rows] == [1, 2]
        assert [r.seq for r in (await anext(fast)).rows] == [3, 4]
        assert [r.seq for r in (await anext(fast)).rows] == [5, 6]
        pending = tasks.create_task(anext(slow))
        await reading.wait()
        await _append_rows(tail_tenant, cid, rid, [row] * 2)
        await hub.publish(tenant_id=tid, conversation_id=cid)
        assert [r.seq for r in (await anext(fast)).rows] == [7, 8]
        resume.set()
        batches = [first, await pending, await anext(slow), await anext(slow)]
        assert [r.seq for batch in batches for r in batch.rows] == list(range(1, 9))
        assert [batch.lagged for batch in batches] == [False, True, True, False]
        assert batches[-1].caught_up and _checked_out_connections() == 0


@pytest.mark.parametrize("hint", [False, True])
async def test_same_watermark_gap_retries_once_per_tick_without_advancing(
    tail_tenant: TailTenant, hint: bool,
) -> None:
    tid = tail_tenant.tenant_id
    cid, rid = await _seed_conversation(tail_tenant)
    await _append_rows(tail_tenant, cid, rid, [(DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "一"})])
    async with get_session_factory().begin() as session:
        await session.execute(sa.update(Conversation).where(Conversation.id == cid).values(last_seq=2))
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as slow,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as fast,
    ):
        first, other = await asyncio.gather(anext(slow), anext(fast))
        assert first == other and not first.caught_up and [r.seq for r in first.rows] == [1]
        gap = TailBatch((), through_seq=2, caught_up=False)
        assert await asyncio.gather(anext(slow), anext(fast)) == [gap, gap]
        assert hub.stats().pages_read == 1
        channel = hub._channels[tid, cid]
        for count in (2, 3):
            await hub._poll_channels()
            assert await asyncio.gather(anext(slow), anext(fast)) == [gap, gap]
            assert hub.stats().pages_read == count and channel.read_seq == 1
            assert [sub.cursor for sub in channel.subscribers] == [1, 1]
        async with get_session_factory().begin() as session:
            session.add(CanonicalEvent(
                tenant_id=tid, conversation_id=cid, run_id=rid, seq=2, event_type=DELTA_STREAM_TYPE,
                stream_type=DELTA_STREAM_TYPE, payload_json={"delta": "二"},
            ))
        if hint:
            await hub.publish(tenant_id=tid, conversation_id=cid)
        else:
            await hub._poll_channels()
        final, other = await asyncio.gather(anext(slow), anext(fast))
        assert final == other and final.caught_up and [r.seq for r in final.rows] == [2]
        assert hub.stats().pages_read == 4 and _checked_out_connections() == 0


async def test_empty_rebuild_does_not_confirm_evicted_rows(tail_tenant: TailTenant) -> None:
    tid = tail_tenant.tenant_id
    cid, rid = await _seed_conversation(tail_tenant)
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "待回补"})
    await _append_rows(tail_tenant, cid, rid, [row] * 6)
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2, window_rows=2)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=4)) as fast,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as slow,
    ):
        assert [r.seq for r in (await anext(fast)).rows] == [5, 6]
        await _soft_delete_through(cid, 6)
        assert await anext(slow) == TailBatch((), 6, False)
        channel = hub._channels[tid, cid]
        assert channel.floor_seq == 4 and channel.subscribers[-1].cursor == 0
        await hub._poll_channels()
        assert await anext(slow) == TailBatch((), 6, False)
        assert hub.stats().pages_read == 3
        async with get_session_factory().begin() as session:
            await session.execute(
                sa.update(CanonicalEvent)
                .where(CanonicalEvent.conversation_id == cid)
                .values(is_deleted=False)
            )
        await hub._poll_channels()
        batches = [await anext(slow) for _ in range(3)]
        assert [r.seq for batch in batches for r in batch.rows] == list(range(1, 7))
        assert hub.stats().pages_read == 5 and batches[-1].caught_up


@pytest.mark.parametrize("confirmed", [False, True])
async def test_deleted_suffix_closes_at_actual_cursor(tail_tenant: TailTenant, confirmed: bool) -> None:
    tid = tail_tenant.tenant_id
    cid, rid = await _seed_conversation(tail_tenant, status="FAILED")
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "已提交"})
    second = ("RUN_FAILED", "run.failed", {"error_code": "FAILED"}) if confirmed else row
    await _append_rows(tail_tenant, cid, rid, [row, second, row])
    async with get_session_factory().begin() as session:
        await session.execute(
            sa.update(CanonicalEvent)
            .where(CanonicalEvent.conversation_id == cid, CanonicalEvent.seq == 3)
            .values(is_deleted=True)
        )
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC)
    service, session, supervisor = _run_service(tail_tenant, hub, base_url="http://127.0.0.1:9/v1")
    try:
        start = await service.tail_run_events(rid, tid, after_seq=2 if confirmed else 0)
        events = await asyncio.wait_for(_drain_run(start), timeout=WAKEUP_BUDGET_SEC)
        expected = [] if confirmed else [(DELTA_STREAM_TYPE, 1), (DELTA_STREAM_TYPE, 2), ("run.failed", 2)]
        assert [(e.type, e.seq) for e in events] == expected
        assert hub.stats().pages_read == 1 and hub.stats().fallback_polls == 0
        assert hub.stats().active_channels == 0
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()


async def test_deleted_window_boundary_cannot_hide_later_terminal(tail_tenant: TailTenant) -> None:
    tid = tail_tenant.tenant_id
    cid, rid = await _seed_conversation(tail_tenant, status="COMPLETED")
    row = (DELTA_STREAM_TYPE, DELTA_STREAM_TYPE, {"delta": "可见正文"})
    await _append_rows(tail_tenant, cid, rid, [row] * 5 + [("RUN_COMPLETED", "run.completed", {})])
    async with get_session_factory().begin() as session:
        await session.execute(
            sa.update(CanonicalEvent)
            .where(CanonicalEvent.conversation_id == cid, CanonicalEvent.seq.in_([4, 5]))
            .values(is_deleted=True)
        )
    hub = EventTailHub(fallback_poll_sec=FAR_FALLBACK_SEC, page_size=2, window_rows=2)
    service, session, supervisor = _run_service(tail_tenant, hub, base_url="http://127.0.0.1:9/v1")
    try:
        high = await service.tail_run_events(rid, tid, after_seq=5)
        low = await service.tail_run_events(rid, tid, after_seq=0)
        async with asyncio.timeout(WAKEUP_BUDGET_SEC):
            latest, earlier = await asyncio.gather(_drain_run(high), _drain_run(low))
        assert [e.seq for e in latest] == [6]
        assert [e.seq for e in earlier] == [1, 2, 3, 6]
        assert earlier[-1] == latest[-1] and earlier[-1].type == "run.completed"
        assert not hub.stats().fallback_polls
    finally:
        await supervisor.close()
        await session.close()
        await hub.aclose()
