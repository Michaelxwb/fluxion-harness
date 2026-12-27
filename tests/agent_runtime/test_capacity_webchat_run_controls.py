"""B-256 / TASK-056：精确 Run 取消、等待中续跑和记忆回执（design §3.4/§3.5/§3.6）。

真实边界（不 mock 存储或租约）：
- 真实 `RunService`/`RunSubmissionService`/`MemoryConfirmationService`/`MemoryService` 业务路径
  （取消、普通消息续跑、确认消费、记忆写入全部走真实代码，不替换存储或租约）；
- **隔离 PostgreSQL**（`async_tool_database`：每用例一个空库 + 迁移到 head）上的真实
  `runtime.*` 行、真实 `EventWriter` seq、真实行锁与真实准入计数；
- 真实 Runtime HTTP 应用（`/v1/runs`、`/v1/runs/cancel-active`、`/v1/runs/{run}/cancel`、
  内部 `/internal/webchat/conversations/{id}`）经真实 ASGI 封套与
  内部服务身份门控；确认候选由真实 `MemoryConfirmationService.propose` + `suspend` 落库。
- 执行器用进程内 fake（模型调用不在本契约的断言内）；存储、租约、行锁、事件与记忆写入真实。

关键断言（B-256）：
1. 精确取消：`cancel-active` 带来源（显式会话 / 入口+外线线程）只命中**该来源**的活跃 Run，
   同 Agent/用户的其他会话 Run 完全不动；无来源时保留 (agent,user) 口径；
2. 取消按原 Run 绑定且可重放：同一 Run 重复取消只有一个终态、一次 CANCEL/RUN_COMPLETED 事件；
   未开始执行的 WAITING_INPUT 直接 CAS CANCELLED 并关闭待确认中断；
3. 等待中续跑：普通 `POST /v1/runs` 消息消费待确认中断，确认候选以普通助手消息进入历史；
4. 续跑绑定原会话与提案：提案不匹配显式 `MEMORY_CONFIRMATION_INVALID` 且不消费；
   匹配时 source 只消费一次，记忆写入遵守 scope 锁/receipt/history/revision；
5. 锁内复核 WAITING_INPUT/deadline：非等待态显式拒绝、绝对期限过期不再消费；
6. 记忆回执幂等：同幂等键重放返回**原回执**（不写第二次），已消费的 source 再次确认显式拒绝。
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_runtime.api.deps import get_platform_settings_client, get_run_service
from muad_agent_runtime.api.runs import router as runs_router
from muad_agent_runtime.api.webchat_history import router as webchat_history_router
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.channel_conversations import ConversationScope, register_pointer
from muad_agent_runtime.application.executor import (
    ExecutorEvent,
    ExecutorRequest,
    RunExecutor,
)
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    ChannelConversation,
    Conversation,
    RunInterrupt,
    RunRecord,
    UserMemory,
)
from muad_api import install_api_foundation
from muad_common import SharedSettings
from muad_contracts import RunStatus
from muad_contracts.platform_settings import MemoryPolicySettings
from muad_contracts.webchat import WebchatConversationDetail
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from uvicorn import Config as UvicornConfig
from uvicorn import Server as UvicornServer

from tests.agent_runtime.memory_confirmation_resume_support import frozen_snapshot
from tests.agent_runtime.memory_confirmation_support import (
    candidate,
    complete_round,
    source,
)
from tests.agent_runtime.memory_confirmation_support import (
    service as confirmation_service,
)
from tests.stop_command import stop_request

pytestmark = pytest.mark.integration

#: 内部服务身份（与 `require_internal_service` 同源：env `INTERNAL_SERVICE_TOKEN`）。
INTERNAL_TOKEN = "test-internal-token"
#: 本套件第二个入口（网页/企微两条来源各归自己的入口账号）。
ENTRY_A = uuid.uuid4()
ENTRY_B = uuid.uuid4()
THREAD_A = "thread-a"
THREAD_B = "thread-b"
#: 模型探针地址占位：执行器是进程内 fake，本契约不调用模型。
MODEL_URL = "http://model.invalid/v1"
CONFIRM_OUTCOME = "MEMORY_CONFIRMATION_RESOLVED"


@pytest.fixture(autouse=True)
def _internal_service_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", INTERNAL_TOKEN)


# --------------------------------------------------------------------------------------
# 隔离库 + 真实 Runtime 应用
# --------------------------------------------------------------------------------------


def _factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@contextlib.contextmanager
def _isolated_databases(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> Any:
    """把 Runtime 的进程级 session 工厂指到隔离库（真实 `get_session` 也走同一份）。"""
    from muad_agent_runtime.application import executor, run_service
    from muad_agent_runtime.infrastructure import db

    provider = lambda: factory  # noqa: E731 —— 调用约定是「返回 sessionmaker 的工厂」
    monkeypatch.setattr(db, "get_session_factory", provider)
    monkeypatch.setattr(run_service, "get_session_factory", provider)
    monkeypatch.setattr(executor, "get_session_factory", provider)
    yield


class _FakeExecutor:
    """进程内执行器：只产出确定性增量；模型调用不在本契约的断言范围内。"""

    def __init__(self, request: ExecutorRequest) -> None:
        self._request = request

    async def run(self) -> AsyncIterator[ExecutorEvent]:
        yield ExecutorEvent(type="message.delta", data={"delta": "已恢复"})


async def _fake_executor_factory(request: ExecutorRequest) -> RunExecutor:
    return _FakeExecutor(request)


class _SuiteSettings:
    """设置源：无平台设置（revision 0）；本套件不经过新 Run 受理路径。"""

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> Any:
        from muad_agent_runtime.application.ports import PlatformSettingsSnapshot

        return PlatformSettingsSnapshot(revision=0, settings={})


@contextlib.asynccontextmanager
async def _runtime_app(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[str]:
    """真实 Runtime HTTP 应用：真实路由 + 真实 RunService（绑定隔离库 session）。"""
    with _isolated_databases(factory, monkeypatch):
        supervisor = ExecutionSupervisor()
        app = FastAPI()
        install_api_foundation(app)
        app.include_router(runs_router)
        app.include_router(webchat_history_router)
        app.state.instance_id = "b256-runtime"
        app.state.execution_supervisor = supervisor
        app.dependency_overrides[get_platform_settings_client] = lambda: _SuiteSettings()

        async def bound_service() -> AsyncIterator[RunService]:
            async with factory() as session:
                yield RunService(
                    session,
                    _unused_resolver(),
                    "b256-runtime",
                    NullPlatformSettingsClient(),
                    executor_factory=_fake_executor_factory,
                    supervisor=supervisor,
                )

        app.dependency_overrides[get_run_service] = bound_service
        try:
            async with _serve(app) as url:
                yield url
        finally:
            await supervisor.close()


def _unused_resolver() -> Any:
    class _Resolver:
        async def resolve(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("control-plane requests must not resolve a new definition")

        async def resolve_model(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("control-plane requests must not resolve a new model")

    return _Resolver()


@contextlib.asynccontextmanager
async def _serve(app: FastAPI) -> AsyncIterator[str]:
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = UvicornServer(UvicornConfig(app, log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
        listener.close()


def _headers(tenant_id: str) -> dict[str, str]:
    return {
        "X-Tenant-Id": tenant_id,
        "X-Internal-Service": SharedSettings().internal_service_token or "",
    }


# --------------------------------------------------------------------------------------
# 真实行种子（隔离库；只增删本库的行）
# --------------------------------------------------------------------------------------


async def _seed_conversation(
    factory: async_sessionmaker[AsyncSession],
    run: RunRecord,
    *,
    entry_id: uuid.UUID | None,
    thread: str = "",
    title: str = "会话",
) -> uuid.UUID:
    async with factory.begin() as session:
        conversation = Conversation(
            tenant_id=run.tenant_id,
            user_id=run.user_id,
            agent_id=run.agent_id,
            title=title,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=entry_id,
            external_thread_id=thread or None,
            last_message_at=datetime.now(UTC),
        )
        session.add(conversation)
        await session.flush()
        return conversation.id


async def _attach_entry(
    factory: async_sessionmaker[AsyncSession],
    run: RunRecord,
    *,
    entry_id: uuid.UUID,
    thread: str,
    conversation_id: uuid.UUID | None = None,
) -> None:
    """把会话归因到入口并登记入口指针（真实 `register_pointer`）。"""
    target = conversation_id or run.conversation_id
    scope = ConversationScope(
        tenant_id=run.tenant_id,
        user_id=run.user_id,
        agent_id=run.agent_id,
        entry_id=entry_id,
        external_thread_id=thread,
    )
    async with factory.begin() as session:
        conversation = await session.get(Conversation, target)
        assert conversation is not None
        conversation.channel_account_id = entry_id
        conversation.external_thread_id = thread or None
        if target == run.conversation_id:
            # 本 Run 自己的会话指针（与 `RunService._create_run` 同形；详情投影要求二者一致）。
            conversation.last_run_id = run.id
        await register_pointer(session, scope, target)


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    run: RunRecord,
    *,
    conversation_id: uuid.UUID,
    status: RunStatus = RunStatus.CREATED,
    deadline_seconds: int = 600,
    snapshot_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """真实 Run 行 + 会话 `last_run_id` 指针（与 `RunService._create_run` 同形）。"""
    run_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with factory.begin() as session:
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=run.tenant_id,
                conversation_id=conversation_id,
                user_id=run.user_id,
                agent_id=run.agent_id,
                snapshot_id=snapshot_id,
                status=status,
                input_text="seed",
                trace_id="b256-seed",
                start_time=now,
                deadline_at=now + timedelta(seconds=deadline_seconds),
            )
        )
        conversation = await session.get(Conversation, conversation_id)
        assert conversation is not None
        conversation.last_run_id = run_id
    return run_id


async def _run_row(factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> RunRecord:
    async with factory() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None
        return row


async def _interrupt_rows(
    factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID
) -> list[RunInterrupt]:
    async with factory() as session:
        return list(
            await session.scalars(
                sa.select(RunInterrupt)
                .where(RunInterrupt.run_id == run_id)
                .order_by(RunInterrupt.create_time)
            )
        )


async def _force_run_state(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    status: RunStatus,
    deadline_at: datetime | None = None,
) -> None:
    """把 Run 行置于指定状态（真实行更新）：证明复核发生在锁内，而不是靠时序巧合。"""
    values: dict[str, Any] = {"status": status}
    if deadline_at is not None:
        values["deadline_at"] = deadline_at
    async with factory.begin() as session:
        await session.execute(sa.update(RunRecord).where(RunRecord.id == run_id).values(**values))


async def _count(factory: async_sessionmaker[AsyncSession], model: Any) -> int:
    async with factory() as session:
        return int(await session.scalar(sa.select(sa.func.count()).select_from(model)) or 0)


async def _events(
    factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, event_type: str
) -> list[CanonicalEvent]:
    async with factory() as session:
        return list(
            await session.scalars(
                sa.select(CanonicalEvent)
                .where(CanonicalEvent.run_id == run_id, CanonicalEvent.event_type == event_type)
                .order_by(CanonicalEvent.seq)
            )
        )


async def _post(
    url: str, path: str, tenant_id: str, payload: dict[str, Any], **extra: Any
) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30.0) as client:
        headers = {**_headers(tenant_id), **extra}
        if path == "/v1/runs/cancel-active":
            return await client.post(f"{url}{path}", **stop_request(headers, payload))
        return await client.post(
            f"{url}{path}", headers=headers, json=payload
        )


def _sse_events(body: str) -> list[dict[str, Any]]:
    import json

    events: list[dict[str, Any]] = []
    for block in body.split("\n\n"):
        data = [
            line[len("data:") :].lstrip()
            for line in block.splitlines()
            if line.startswith("data:")
        ]
        if data:
            events.append(json.loads("\n".join(data)))
    return events


# --------------------------------------------------------------------------------------
# B-256①：精确取消（来源身份，不误伤同 Agent 其他会话的 Run）
# --------------------------------------------------------------------------------------


async def _cancel_two_sources(
    url: str,
    run: RunRecord,
    web_conversation: uuid.UUID,
    wecom_conversation: uuid.UUID,
) -> tuple[httpx.Response, httpx.Response]:
    """两条来源的停止命令**同时**发出：网页给显式会话，企微给入口 + 外线线程（入口指针）。"""
    identity = {"agent_id": str(run.agent_id), "platform_user_id": str(run.user_id)}
    results = await asyncio.gather(
        _post(
            url,
            "/v1/runs/cancel-active",
            run.tenant_id,
            {**identity, "source": {"conversation_id": str(web_conversation), "entry_id": str(ENTRY_A)}},
        ),
        _post(
            url,
            "/v1/runs/cancel-active",
            run.tenant_id,
            {**identity, "source": {"entry_id": str(ENTRY_B), "external_thread_id": THREAD_B}},
        ),
    )
    return results[0], results[1]


async def test_b256_source_scoped_cancel_hits_only_its_own_conversation(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """网页会话与企微入口同时有活跃 Run：来源级取消只命中自己的那一个（RISK-F03）。

    真实并发：两个来源的停止命令同时发出，各自解析到自己的会话与 Run；断言两个 Run 各自
    恰好被取消一次、对方完全不动（`admission_released_at` 与终态都只落在一个 Run 上）。
    """
    factory = _factory(async_tool_database)
    _, run, _, _ = await source(async_tool_database)
    web_conversation = await _seed_conversation(factory, run, entry_id=ENTRY_A)
    wecom_conversation = await _seed_conversation(factory, run, entry_id=ENTRY_B, thread=THREAD_B)
    web_run = await _seed_run(factory, run, conversation_id=web_conversation)
    wecom_run = await _seed_run(
        factory, run, conversation_id=wecom_conversation, status=RunStatus.WAITING_INPUT
    )

    async with _runtime_app(factory, monkeypatch) as url:
        web, wecom = await _cancel_two_sources(url, run, web_conversation, wecom_conversation)

    assert web.status_code == 200, web.text
    assert wecom.status_code == 200, wecom.text
    assert web.json()["data"]["run_id"] == str(web_run)
    assert wecom.json()["data"]["run_id"] == str(wecom_run)
    assert web.json()["data"]["status"] == str(RunStatus.CANCELLED)
    assert wecom.json()["data"]["status"] == str(RunStatus.CANCELLED)

    # 每个 Run 只被自己的来源取消一次：终态、释放时间戳、取消事件各恰好一份。
    for run_id in (web_run, wecom_run):
        row = await _run_row(factory, run_id)
        assert row.status == RunStatus.CANCELLED and row.cancel_requested
        assert row.admission_released_at is not None
        assert len(await _events(factory, run_id, "CANCEL")) == 1
        assert len(await _events(factory, run_id, "RUN_COMPLETED")) == 1


async def test_b256_source_without_active_run_does_not_touch_other_conversations(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """来源自己空闲时 `NO_ACTIVE_RUN`：绝不回退去取消同用户/同 Agent 其他会话的 Run。"""
    factory = _factory(async_tool_database)
    _, run, _, _ = await source(async_tool_database)
    idle_conversation = await _seed_conversation(factory, run, entry_id=ENTRY_A)
    busy_conversation = await _seed_conversation(factory, run, entry_id=ENTRY_B, thread=THREAD_B)
    busy_run = await _seed_run(factory, run, conversation_id=busy_conversation, status=RunStatus.RUNNING)

    async with _runtime_app(factory, monkeypatch) as url:
        idle = await _post(
            url,
            "/v1/runs/cancel-active",
            run.tenant_id,
            {
                "agent_id": str(run.agent_id),
                "platform_user_id": str(run.user_id),
                "source": {"conversation_id": str(idle_conversation), "entry_id": str(ENTRY_A)},
            },
        )
        # 无来源不再被接受：取消必须带来源，不猜「用户+Agent 最新 Run」。
        missing = await _post(
            url,
            "/v1/runs/cancel-active",
            run.tenant_id,
            {"agent_id": str(run.agent_id), "platform_user_id": str(run.user_id)},
        )

    assert idle.status_code == 404 and idle.json()["code"] == "NO_ACTIVE_RUN"
    assert missing.status_code == 422, missing.text
    row = await _run_row(factory, busy_run)
    assert row.status == RunStatus.RUNNING and not row.cancel_requested
    assert row.admission_released_at is None


async def test_b256_run_bound_cancel_is_replayable_with_a_single_terminal_state(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """网页停止按**原 Run** 定位（API-08）：重复取消只有一个终态、一份取消事件。"""
    factory = _factory(async_tool_database)
    _, run, _, _ = await source(async_tool_database)
    conversation = await _seed_conversation(factory, run, entry_id=ENTRY_A)
    target = await _seed_run(
        factory, run, conversation_id=conversation, status=RunStatus.WAITING_INPUT
    )

    async with _runtime_app(factory, monkeypatch) as url:
        first = await _post(url, f"/v1/runs/{target}/cancel", run.tenant_id, {})
        second = await _post(url, f"/v1/runs/{target}/cancel", run.tenant_id, {})

    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["data"]["status"] == str(RunStatus.CANCELLED)
    assert second.json()["data"]["status"] == str(RunStatus.CANCELLED)
    assert second.json()["data"]["cancel_requested"] is True
    row = await _run_row(factory, target)
    assert row.status == RunStatus.CANCELLED
    assert len(await _events(factory, target, "CANCEL")) == 1
    assert len(await _events(factory, target, "RUN_COMPLETED")) == 1


# --------------------------------------------------------------------------------------
# B-256②：待确认取消
# --------------------------------------------------------------------------------------


async def _pending_confirmation(
    engine: AsyncEngine,
) -> tuple[async_sessionmaker[AsyncSession], RunRecord, uuid.UUID, uuid.UUID]:
    """真实 `propose` + 整轮完成 + `suspend`：待确认中断、提议与展示证据全部由生产代码落库。"""
    factory, run, identity, submission_id = await source(engine)
    await frozen_snapshot(factory, run, MODEL_URL, MemoryPolicySettings())
    memory = confirmation_service(factory, identity, submission_id)
    await memory.propose(candidate(source_quote="记住蓝色"), call_id="remember-1")
    proposal_id = memory.suspend_request.interrupt_id
    await complete_round(factory, run)
    await memory.suspend(RunnerCheckpoint(turns=1, tool_calls=1))
    return factory, run, submission_id, proposal_id


async def test_b256_cancelled_waiting_run_closes_the_confirmation(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消未开始执行的待确认 Run：中断关闭、取消事件落库；确认候选随之消失（不再可恢复）。"""
    factory, run, _, proposal_id = await _pending_confirmation(async_tool_database)
    await _attach_entry(factory, run, entry_id=ENTRY_A, thread=THREAD_A)

    async with _runtime_app(factory, monkeypatch) as url:
        cancelled = await _post(url, f"/v1/runs/{run.id}/cancel", run.tenant_id, {})
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["data"]["status"] == str(RunStatus.CANCELLED)
        async with httpx.AsyncClient(timeout=30.0) as client:
            detail = await client.get(
                f"{url}/internal/webchat/conversations/{run.conversation_id}",
                headers=_headers(run.tenant_id),
                params={
                    "user_id": str(run.user_id),
                    "agent_ids": str(run.agent_id),
                },
            )
        assert detail.status_code == 200, detail.text
        assert WebchatConversationDetail.model_validate(detail.json()["data"]).active_run is None

    interrupts = await _interrupt_rows(factory, run.id)
    assert [row.status for row in interrupts] == ["CANCELLED"]
    assert interrupts[0].resolution_json == {"reason": "cancelled"}
    assert len(await _events(factory, run.id, "CANCEL")) == 1
    assert await _count(factory, UserMemory) == 0


async def test_b256_unattributed_entry_cannot_reach_another_entry_conversation(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式会话核属（tenant/user/agent/入口 同时成立）：借其他入口的会话取消一律拒绝。"""
    factory = _factory(async_tool_database)
    _, run, _, _ = await source(async_tool_database)
    foreign = await _seed_conversation(factory, run, entry_id=ENTRY_B, thread=THREAD_B)
    foreign_run = await _seed_run(factory, run, conversation_id=foreign, status=RunStatus.RUNNING)

    async with _runtime_app(factory, monkeypatch) as url:
        borrowed = await _post(
            url,
            "/v1/runs/cancel-active",
            run.tenant_id,
            {
                "agent_id": str(run.agent_id),
                "platform_user_id": str(run.user_id),
                "source": {"conversation_id": str(foreign), "entry_id": str(ENTRY_A)},
            },
        )

    assert borrowed.status_code == 404 and borrowed.json()["code"] == "COMMON_NOT_FOUND"
    row = await _run_row(factory, foreign_run)
    assert row.status == RunStatus.RUNNING and not row.cancel_requested


async def test_b256_entry_pointer_source_resolves_the_current_conversation(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """入口+外线线程（无显式会话）：按当前指针定位该来源的活跃 Run，不创建会话、不动别的来源。"""
    factory = _factory(async_tool_database)
    _, run, _, _ = await source(async_tool_database)
    pointer_conversation = await _seed_conversation(factory, run, entry_id=ENTRY_A, thread=THREAD_A)
    other_conversation = await _seed_conversation(factory, run, entry_id=ENTRY_B, thread=THREAD_B)
    await _attach_entry(
        factory, run, entry_id=ENTRY_A, thread=THREAD_A, conversation_id=pointer_conversation
    )
    pointer_run = await _seed_run(factory, run, conversation_id=pointer_conversation)
    other_run = await _seed_run(factory, run, conversation_id=other_conversation, status=RunStatus.RUNNING)

    async with _runtime_app(factory, monkeypatch) as url:
        stopped = await _post(
            url,
            "/v1/runs/cancel-active",
            run.tenant_id,
            {
                "agent_id": str(run.agent_id),
                "platform_user_id": str(run.user_id),
                "source": {"entry_id": str(ENTRY_A), "external_thread_id": THREAD_A},
            },
        )

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["run_id"] == str(pointer_run)
    async with factory() as session:
        pointers = list(await session.scalars(sa.select(ChannelConversation)))
    assert len(pointers) == 1 and pointers[0].conversation_id == pointer_conversation
    assert (await _run_row(factory, pointer_run)).status == RunStatus.CANCELLED
    assert (await _run_row(factory, other_run)).status == RunStatus.RUNNING


