import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from muad_agent_core.agent.termination import (
    FailureEvidence,
    FailureState,
    TerminationSnapshot,
)
from muad_agent_runtime.application import run_service as run_service_module
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionLeaseLost,
    ExecutionLifecycle,
    ExecutionStopReason,
    bind_execution_lifecycle,
    claim_continuation,
    reset_execution_lifecycle,
)
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.continuation_execution import continuation_executor
from muad_agent_runtime.application.executor import (
    ExecutionDefaults,
    ExecutorEvent,
    ExecutorFactory,
    ExecutorRequest,
    RunExecutor,
)
from muad_agent_runtime.application.reply_locale import freeze_reply_locale
from muad_agent_runtime.application.run_deadline import expire_run
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import (
    RunService,
    build_snapshot,
    is_transient_db_error,
    reap_abandoned_runs,
    run_terminal_once_with_fast_retry,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    MessageDelivery,
    RunRecord,
    RunSubmission,
)
from muad_contracts import (
    AttachmentRef,
    ChannelContext,
    MessageInput,
    ResolveDefinitionRequest,
    ResolveDefinitionResponse,
    RunRequest,
    RunStatus,
)
from muad_contracts.platform_settings import NullPlatformSettingsClient, PlatformSettingsSnapshot
from sqlalchemy import select
from sqlalchemy.exc import DisconnectionError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.conftest import FakeResolveClient, TenantContext

ENTRY_ID = uuid.uuid4()


def _request(tenant: TenantContext, text: str = "hello") -> RunRequest:
    return RunRequest(
        agent_id=tenant.agent_id,
        platform_user_id=tenant.platform_user_id,
        channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        message=MessageInput(id=f"msg-{uuid.uuid4()}", text=text),
    )


async def _insert_run(
    tenant: TenantContext,
    status: str,
    *,
    lease_until: datetime | None = None,
    lease_owner: str | None = "instance-a",
) -> uuid.UUID:
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=ENTRY_ID,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="pending input",
            # 生产 Run 行总有受理时间：续跑的受理回执要把状态投影回给调用方（TASK-010）。
            start_time=datetime.now(UTC),
            deadline_at=datetime.now(UTC) + timedelta(minutes=2),
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
            lease_until=lease_until or datetime.now(UTC) + timedelta(seconds=60),
            lease_owner=lease_owner,
        )
        session.add(run)
        await session.commit()
        return run.id


async def _wait_running(session_factory, run_id) -> None:
    """`run.created` 只证明存储行已提交；取消必须发生在协作式执行真正开始之后。"""
    for _ in range(500):
        async with session_factory() as probe:
            run = await probe.get(RunRecord, run_id)
            if run is not None and run.status == RunStatus.RUNNING:
                return
        await asyncio.sleep(0.01)
    raise AssertionError("Run 未在取消前进入 RUNNING")


async def _business_event_types(session_factory, conversation_id) -> list[str]:
    async with session_factory() as session:
        _, event_types = await _business_events(session, conversation_id)
    return event_types


async def _streamed_assistant_messages(session_factory, conversation_id):
    """取消/完成终态落下的助手消息（stream_type 为空的事件级消息）。"""
    async with session_factory() as session:
        return (
            await session.scalars(
                select(CanonicalEvent).where(
                    CanonicalEvent.conversation_id == conversation_id,
                    CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
                    CanonicalEvent.stream_type.is_(None),
                )
            )
        ).all()


async def _cancel_run(session_factory, fake_resolve, run_id, tenant_id):
    async with session_factory() as cancel_session:
        canceller = RunService(
            cancel_session,
            fake_resolve,
            "instance-b",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        return await canceller.cancel_run(run_id, tenant_id)


async def test_cooperative_cancel_stops_running_execution(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
) -> None:
    gate = asyncio.Event()
    class GatedExecutor:
        def __init__(self, request):
            self.request = request
        async def run(self):
            yield ExecutorEvent("message.delta", {"delta": "started"})
            await gate.wait()
            if not await self.request.is_cancel_requested():
                yield ExecutorEvent("message.delta", {"delta": "done"})
    async def gated_factory(request):
        return GatedExecutor(request)
    session_factory = get_session_factory()
    async with session_factory() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=gated_factory,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(_request(tenant), tenant.tenant_id)
        iterator = started.events
        first = await anext(iterator)
        assert first.type == "run.created"

        await _wait_running(session_factory, started.run_id)
        cancelled = await _cancel_run(
            session_factory, fake_resolve, started.run_id, tenant.tenant_id
        )
        assert cancelled.status == RunStatus.RUNNING
        assert cancelled.cancel_requested is True
        gate.set()

        remaining = [event async for event in iterator]
        assert remaining[-1].type == "run.completed"
        assert remaining[-1].data["status"] == "CANCELLED"

    async with session_factory() as session:
        run = await session.get(RunRecord, started.run_id)
        assert run is not None
        assert run.status == "CANCELLED"
        assert run.end_time is not None
    # 取消前已输出的正文必须作为可投影的助手消息落库，否则刷新后整段消失。
    assert await _business_event_types(session_factory, started.conversation_id) == [
        "USER_MESSAGE",
        "ASSISTANT_MESSAGE",
        "CANCEL",
    ]
    streamed = await _streamed_assistant_messages(session_factory, started.conversation_id)
    assert streamed[0].payload_json == {"text": "started"}


async def test_cooperative_cancel_with_published_preview_skips_extra_message(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
) -> None:
    """预览事务已落库后取消：正文已持久化，不再补消息，避免重复气泡。"""
    gate = asyncio.Event()

    class PreviewExecutor:
        def __init__(self, request):
            self.request = request

        async def run(self):
            yield ExecutorEvent("message.delta", {"delta": "draft-card"})
            await gate.wait()
            yield ExecutorEvent(
                "runner.outcome",
                {"status": "COMPLETED", "final_text": "draft-card", "preview_published": True},
            )

    async def preview_factory(request):
        return PreviewExecutor(request)

    session_factory = get_session_factory()
    async with session_factory() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=preview_factory,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(_request(tenant), tenant.tenant_id)
        iterator = started.events
        first = await anext(iterator)
        assert first.type == "run.created"
        await _wait_running(session_factory, started.run_id)
        cancelled = await _cancel_run(
            session_factory, fake_resolve, started.run_id, tenant.tenant_id
        )
        assert cancelled.cancel_requested is True
        gate.set()
        remaining = [event async for event in iterator]
        assert remaining[-1].type == "run.completed"

    assert await _business_event_types(session_factory, started.conversation_id) == [
        "USER_MESSAGE",
        "CANCEL",
    ]
    assert await _streamed_assistant_messages(session_factory, started.conversation_id) == []


async def test_cooperative_cancel_without_text_writes_no_empty_message(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
) -> None:
    """取消时还没产出正文：不补空的助手消息，保持 USER_MESSAGE → CANCEL。"""
    gate = asyncio.Event()

    class SilentExecutor:
        def __init__(self, request):
            self.request = request

        async def run(self):
            await gate.wait()
            if not await self.request.is_cancel_requested():
                yield ExecutorEvent("message.delta", {"delta": "late"})

    async def silent_factory(request):
        return SilentExecutor(request)

    session_factory = get_session_factory()
    async with session_factory() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=silent_factory,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(_request(tenant), tenant.tenant_id)
        iterator = started.events
        first = await anext(iterator)
        assert first.type == "run.created"
        await _wait_running(session_factory, started.run_id)
        cancelled = await _cancel_run(
            session_factory, fake_resolve, started.run_id, tenant.tenant_id
        )
        assert cancelled.cancel_requested is True
        gate.set()
        remaining = [event async for event in iterator]
        assert remaining[-1].type == "run.completed"

    assert await _business_event_types(session_factory, started.conversation_id) == [
        "USER_MESSAGE",
        "CANCEL",
    ]


async def test_cancel_run_returns_cancelling_for_running_run(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    run_id = await _insert_run(tenant, "RUNNING")
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        run = await service.cancel_run(run_id, tenant.tenant_id)
        assert run.status == RunStatus.RUNNING
        assert run.cancel_requested is True


async def test_reap_abandoned_marks_expired_lease_failed(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    expired_lease = datetime.now(UTC) - timedelta(seconds=60)
    fresh_lease = datetime.now(UTC) + timedelta(seconds=60)
    expired_run_id = await _insert_run(tenant, "RUNNING", lease_until=expired_lease)
    fresh_run_id = await _insert_run(tenant, "RUNNING", lease_until=fresh_lease)

    async with get_session_factory()() as session:
        reaped = await RunService(
            session, fake_resolve, "reaper", NullPlatformSettingsClient(), supervisor=ExecutionSupervisor()
        ).reap_abandoned()
    assert reaped == 1

    async with get_session_factory()() as session:
        expired = await session.get(RunRecord, expired_run_id)
        assert expired is not None
        assert expired.status == "FAILED"
        assert expired.error_code == "RUN_ABANDONED"
        assert expired.end_time is not None
        fresh = await session.get(RunRecord, fresh_run_id)
        assert fresh is not None
        assert fresh.status == "RUNNING"


async def test_reap_abandoned_module_function_counts_rows(
    tenant: TenantContext,
) -> None:
    await _insert_run(tenant, "RUNNING", lease_until=datetime.now(UTC) - timedelta(seconds=10))
    reaped = await reap_abandoned_runs(get_session_factory())
    assert reaped == 1


async def test_renew_lease_extends_only_running_runs(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    stale_lease = datetime.now(UTC) + timedelta(seconds=1)
    running_id = await _insert_run(tenant, "RUNNING", lease_until=stale_lease)
    completed_id = await _insert_run(tenant, "COMPLETED")

    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        assert await service._renew_lease(await session.get(RunRecord, running_id)) is True
        assert await service._renew_lease(await session.get(RunRecord, completed_id)) is False

    async with get_session_factory()() as session:
        run = await session.get(RunRecord, running_id)
        assert run is not None
        assert run.heartbeat_at is not None
        assert run.lease_until is not None
        assert run.lease_until > stale_lease


async def test_client_disconnect_keeps_supervised_execution_running(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
) -> None:
    """HTTP tail disconnect leaves the process-owned execution alive to complete."""
    gate = asyncio.Event()
    class GatedExecutor:
        async def run(self):
            yield ExecutorEvent("message.delta", {"delta": "started"})
            await gate.wait()
            yield ExecutorEvent("message.delta", {"delta": "done"})
    async def gated_factory(request):
        return GatedExecutor()
    supervisor = ExecutionSupervisor()
    session_factory = get_session_factory()
    async with session_factory() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=gated_factory,
            supervisor=supervisor,
        )
        started = await service.start(_request(tenant), tenant.tenant_id)
        iterator = started.events
        first = await anext(iterator)
        assert first.type == "run.created"
        # 领取/消费在后台任务里启动：等监督器真正接管后再断言持久状态
        async with asyncio.timeout(5):
            while supervisor.execution_count == 0:
                await asyncio.sleep(0.01)

        await iterator.aclose()

    async with session_factory() as session:
        run = await session.get(RunRecord, started.run_id)
        assert run is not None
        assert run.status == RunStatus.RUNNING
        assert run.cancel_requested is False
    assert supervisor.execution_count == 1
    gate.set()
    async with asyncio.timeout(5):
        while supervisor.execution_count:
            await asyncio.sleep(.01)
    async with session_factory() as session:
        run = await session.get(RunRecord, started.run_id)
        assert run.status == RunStatus.COMPLETED and not run.cancel_requested
    await supervisor.close()


async def _business_events(
    session: AsyncSession,
    conversation_id: uuid.UUID,
) -> tuple[list[int], list[str]]:
    rows = (
        await session.scalars(
            select(CanonicalEvent)
            .where(
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.stream_type.is_(None),
            )
            .order_by(CanonicalEvent.seq)
        )
    ).all()
    return [row.seq for row in rows], [row.event_type for row in rows]


class RecordingCredentialsClient:
    def __init__(self, *, api_key: str = "sk-api09", secret: str = "mcp-secret") -> None:
        self.api_key = api_key
        self.secret = secret
        self.payloads: list[dict[str, object]] = []

    async def resolve_credentials(
        self, *, tenant_id: str, payload: dict[str, object], trace_id: str = ""
    ) -> dict[str, object]:
        self.payloads.append(payload)
        mcp_ids = payload.get("mcp_server_ids") or []
        return {
            "model": {"id": str(payload.get("model_id")), "api_key": self.api_key},
            "mcp_servers": [
                {"mcp_server_id": str(mcp_id), "auth_secret": self.secret}
                for mcp_id in mcp_ids
            ],
        }


async def _seed_waiting_run_with_snapshot(
    tenant: TenantContext,
    resolved: Any,
) -> tuple[uuid.UUID, uuid.UUID]:
    """真实等待 Run + 它自己的冻结快照；续接走普通消息入口（`RunService.start`）。"""
    from muad_agent_runtime.application.run_service import build_snapshot

    conv_id, run_id = uuid.uuid4(), uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=conv_id,
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                status="ACTIVE",
                last_seq=0,
                # 显式会话核属（IM 通道严格）：请求入口必须与会话入口一致。
                channel_account_id=ENTRY_ID,
            )
        )
        run = RunRecord(
            id=run_id,
            tenant_id=tenant.tenant_id,
            conversation_id=conv_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="WAITING_INPUT",
            input_text="hi",
            # 生产 Run 行总有受理时间：续跑的受理回执要把状态投影回给调用方（TASK-010）。
            start_time=datetime.now(UTC),
            deadline_at=datetime.now(UTC) + timedelta(minutes=2),
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
        )
        session.add(run)
        # bwrap 模式下的新建路径会默认冻结工作区附件输入策略；种子快照与生产口径一致。
        snapshot = build_snapshot(
            tenant_id=tenant.tenant_id,
            resolved=resolved,
            execution=ExecutionDefaults(workspace_inputs=WorkspaceInputPolicy()),
        )
        session.add(snapshot)
        await session.flush()
        run.snapshot_id = snapshot.id
        await session.commit()
    return conv_id, run_id


def _continuation_request(
    tenant: TenantContext, conversation_id: uuid.UUID, text: str = "answer"
) -> RunRequest:
    return RunRequest(
        agent_id=tenant.agent_id,
        platform_user_id=tenant.platform_user_id,
        conversation_id=conversation_id,
        channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        message=MessageInput(id=f"msg-{uuid.uuid4()}", text=text),
    )


async def test_continuation_uses_api09_credentials_in_memory(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """普通消息续接等待中的 Run：凭据按冻结主键走 API-09，密钥只进内存。"""
    from muad_agent_runtime.infrastructure.models.runtime import RuntimeSnapshot

    from agent_runtime.conftest import FakeExecutor

    resolved = fake_resolve.response
    conversation_id, run_id = await _seed_waiting_run_with_snapshot(tenant, resolved)
    seen: list[ExecutorRequest] = []

    async def factory(request: ExecutorRequest) -> RunExecutor:
        seen.append(request)
        return FakeExecutor(request)

    credentials = RecordingCredentialsClient()
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=factory,
            credentials_client=credentials,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(
            _continuation_request(tenant, conversation_id),
            tenant.tenant_id,
            idempotency_key=uuid.uuid4().hex,
        )
        [event async for event in started.events]

    assert seen[0].model.api_key == "sk-api09"
    assert seen[0].credentials.mcp_secrets == {
        str(resolved.mcp_servers[0].mcp_server_id): "mcp-secret"
    }
    payload = credentials.payloads[0]
    assert payload["execution_ref"] == {"type": "RUN", "id": str(run_id)}
    assert payload["model_id"] == str(resolved.model.id)

    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None and run.snapshot_id is not None
        snapshot = await session.get(RuntimeSnapshot, run.snapshot_id)
        assert snapshot is not None
        assert "api_key" not in snapshot.model_json


async def test_inbound_channel_reaches_executor_as_delivery_route(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
) -> None:
    """入站渠道持久化到 Run，并作为后台 Task/Schedule 的 delivery_route 传给执行器。"""
    captured: list[Any] = []

    async def capturing_factory(request: Any) -> Any:
        captured.append(request)
        return await executor_factory(request)

    request = RunRequest(
        agent_id=tenant.agent_id,
        platform_user_id=tenant.platform_user_id,
        channel=ChannelContext(
            type="WECOM",
            entry_id=ENTRY_ID,
            bot_id="bot-1",
            external_user_id="wotv-9",
            external_conversation_id="conv-9",
        ),
        message=MessageInput(id=f"msg-{uuid.uuid4()}", text="hi"),
    )
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=capturing_factory,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(request, tenant.tenant_id)
        _ = [event async for event in started.events]

    route = captured[0].run_context.delivery_route
    assert route is not None
    assert (route.bot_id, route.external_user_id, route.external_conversation_id) == (
        "bot-1",
        "wotv-9",
        "conv-9",
    )
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, started.run_id)
    assert run is not None and run.channel_json["external_user_id"] == "wotv-9"


async def test_reaped_run_stops_the_executor_liveness_check(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[RULE-snapshot-001] Run 离开 RUNNING/WAITING_INPUT ⇒ 执行器必须停。

    这是执行器唯一的存活回调：它为 True 时 runner 在每次模型调用/工具调用前中止。此前它只看
    `cancel_requested`，于是被 Reaper 置 FAILED 的 Run 仍会继续建任务、发消息、写产物 —— 与
    接管它的那条 Run 同时产生副作用（2026-10-06 review）。
    """
    run_id = await _insert_run(tenant, "RUNNING")
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        row = await session.get(RunRecord, run_id)
        assert await service._cancel_state_in_db(row) is False, "RUNNING with live identity can run"
        assert row is not None
        row.status = "FAILED"  # Reaper 按租约回收
        await session.commit()
        assert await service._cancel_state_in_db(row) is True, "已被回收 ⇒ 停"

        row.status = "WAITING_INPUT"  # 暂停等输入仍算"在跑"：那一轮要跑完收尾
        await session.commit()
        assert await service._cancel_state_in_db(row) is True


async def test_cancel_that_loses_the_cas_writes_no_fake_terminal_state(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[RULE-snapshot-001] cancel 的 CAS 零行 ⇒ 一行事件都不写，按事实返回。

    复现：Run 停在 WAITING_INPUT，用户取消的同时另一条 resume 抢先把状态翻成 RUNNING。
    此前零行更新的结果被丢弃，照旧写 CANCEL + RUN_COMPLETED(CANCELLED) ⇒ 库里 Run 是 RUNNING、
    事件日志却宣称已取消（2026-10-06 review）。
    """
    run_id = await _insert_run(tenant, "WAITING_INPUT")
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        stale = await session.get(RunRecord, run_id)
        assert stale is not None and stale.status == "WAITING_INPUT"

        # 并发 resume 抢先：它的 CAS 条件正是 WAITING_INPUT
        async with get_session_factory()() as winner:
            row = await winner.get(RunRecord, run_id)
            assert row is not None
            row.status = "RUNNING"
            await winner.commit()

        cancelled = await service._cancel(stale)

    assert cancelled.status == "RUNNING", "CAS 落败 ⇒ 不谎报已取消"
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None and row.status == "RUNNING"
        events = (await session.scalars(select(CanonicalEvent).where(CanonicalEvent.run_id == run_id))).all()
    assert [e.event_type for e in events if e.event_type in ("CANCEL", "RUN_COMPLETED")] == []


async def test_finalize_with_lost_terminal_cas_does_not_crash(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[RULE-snapshot-001] 终态 CAS 落败的收尾路径不得碰已过期的 ORM 对象。

    此前 rollback 之后继续用 `row`（`_terminal_event` 要读 id/conversation_id/status），异步
    会话下抛 MissingGreenlet（2026-10-06 review）。让 Run 停在 WAITING_INPUT，CAS（只认
    RUNNING）必然零行，确定性地走这条分支。
    """
    run_id = await _insert_run(tenant, "WAITING_INPUT")
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        run = await session.get(RunRecord, run_id)
        assert run is not None
        with pytest.raises(ExecutionLeaseLost):
            await service._finalize_run(run, uuid.uuid4(), "done", agent_key="agent")
    async with get_session_factory()() as session:
        rows = (await session.scalars(select(CanonicalEvent).where(CanonicalEvent.run_id == run_id))).all()
    assert [r.event_type for r in rows if r.event_type in ("RUN_COMPLETED", "RUN_FAILED")] == []


async def test_finalize_run_fences_lease_expiry_after_ensure(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ensure 通过后租约在终态 UPDATE 前过期：SQL 栅栏拒绝，不写终态/事件。"""
    run_id = await _insert_run(
        tenant,
        "RUNNING",
        lease_until=datetime.now(UTC) + timedelta(milliseconds=250),
    )
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )

        async def slow_task_family(*_args: Any, **_kwargs: Any) -> None:
            await asyncio.sleep(0.5)
            return None

        monkeypatch.setattr(run_service_module, "read_run_task_family", slow_task_family)
        with pytest.raises(ExecutionLeaseLost):
            await service._finalize_run(run, uuid.uuid4(), "done", agent_key="agent")
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None and row.status == "RUNNING"
        assert row.lease_owner == "instance-a"
        events = (
            await session.scalars(
                select(CanonicalEvent).where(CanonicalEvent.run_id == run_id)
            )
        ).all()
    assert [e.event_type for e in events if e.event_type in ("RUN_COMPLETED", "RUN_FAILED")] == []


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("rejected", ["owner", "epoch"])
async def test_finalize_rejects_owner_or_epoch_switched_before_lock(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    failure: bool,
    rejected: str,
) -> None:
    run_id = await _insert_run(tenant, "RUNNING")
    async with get_session_factory()() as session:
        stale = await session.get(RunRecord, run_id)
        assert stale is not None
        async with get_session_factory()() as other:
            row = await other.get(RunRecord, run_id)
            assert row is not None
            if rejected == "owner":
                row.lease_owner = "new-owner"
            else:
                row.execution_epoch += 1
            await other.commit()
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        with pytest.raises(ExecutionLeaseLost):
            if failure:
                await service._finalize_failed(
                    stale, uuid.uuid4(), RuntimeError("failed"), agent_key="agent"
                )
            else:
                await service._finalize_run(stale, uuid.uuid4(), "done", agent_key="agent")
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None and row.status == "RUNNING"
        events = (
            await session.scalars(
                select(CanonicalEvent).where(CanonicalEvent.run_id == run_id)
            )
        ).all()
    assert [e.event_type for e in events if e.event_type in ("RUN_COMPLETED", "RUN_FAILED")] == []


async def _take_over_created_run(
    run_id: uuid.UUID, resolver: FakeResolveClient, factory: ExecutorFactory,
) -> None:
    claimed = await claim_continuation(
        get_session_factory(), run_id=run_id, instance_id="instance-b", lease_sec=60,
    )
    assert claimed is not None
    credentials = RecordingCredentialsClient()
    execute = continuation_executor(
        resolver, credentials, NullPlatformSettingsClient(), ExecutionSupervisor(), factory,
        instance_id="instance-b",
    )
    await execute(claimed)
    assert credentials.payloads


@pytest.mark.integration
@pytest.mark.parametrize(("attached", "takeover"), [(False, False), (True, False), (True, True)])
async def test_first_claim_keeps_committed_input_and_replays_one_start(
    tenant: TenantContext, fake_resolve: FakeResolveClient, executor_factory: ExecutorFactory,
    monkeypatch: pytest.MonkeyPatch, execution_supervisor_boundary: ExecutionSupervisor,
    attached: bool, takeover: bool,
) -> None:
    request = _request(tenant)
    if attached:
        request.message.type = "attachment"
        request.message.attachments.append(AttachmentRef(
            storage_key="inbound/first/0", kind="DOCUMENT", media_type="text/plain",
            size=12, filename="首轮.txt", checksum="sha256:" + "c" * 64, source_channel="WECOM",
        ))
    seen: list[ExecutorRequest] = []

    async def capture(item: ExecutorRequest) -> RunExecutor:
        seen.append(item)
        return await executor_factory(item)

    supervisor = execution_supervisor_boundary
    if takeover:
        await supervisor.close()  # 让本地无法领取，另一实例从 PG 恢复。
    async with get_session_factory()() as session, asyncio.timeout(10):
        service = RunService(
            session, fake_resolve, "instance-a", NullPlatformSettingsClient(),
            executor_factory=capture, supervisor=supervisor,
        )
        read_start = AsyncMock(wraps=run_service_module.read_segment_start)
        read_attachments = AsyncMock(wraps=service._load_inbound_attachments)
        monkeypatch.setattr(run_service_module, "read_segment_start", read_start)
        monkeypatch.setattr(service, "_load_inbound_attachments", read_attachments)
        started = await service.start(request, tenant.tenant_id)
        if takeover:
            await _take_over_created_run(started.run_id, fake_resolve, capture)
        events = [item async for item in started.events]
        replay = await service.start(request, tenant.tenant_id)
        assert [item async for item in replay.events] == events
        artifact_id = await session.scalar(select(Artifact.id).where(
            Artifact.tenant_id == tenant.tenant_id, Artifact.run_id == started.run_id,
        ))

    if not takeover:
        read_start.assert_not_awaited()
        read_attachments.assert_not_awaited()
    assert len(seen) == 1 and replay.run_id == started.run_id
    assert [item for item in events if item.type == "run.created"] == [events[0]]
    assert events[0].data["resumed"] is False and events[-1].data["status"] == "COMPLETED"
    if attached:
        assert artifact_id is not None and str(artifact_id) in str(seen[0].input_content)
    else:
        assert seen[0].input_content == request.message.text


async def test_auto_resume_keeps_attachments_of_the_new_message(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
) -> None:
    """[审查 2026-10-06] `WAITING_INPUT` 期间用户发来的附件必须与新文本一起进去。

    自动 resume 此前只取 `message.text`：附件既不落 `artifact` 行、也不进事件、更没进执行器，
    等于**静默丢弃**（用户以为把文件发出去了）。
    """
    run_id = await _insert_run(tenant, "WAITING_INPUT")
    async with get_session_factory()() as session:
        # 续跑从**已落库的快照**重建 Agent/Model/Skill/MCP ⇒ 这一行必须真的存在
        snapshot = build_snapshot(tenant_id=tenant.tenant_id, resolved=fake_resolve.response)
        session.add(snapshot)
        await session.flush()
        run = await session.get(RunRecord, run_id)
        assert run is not None
        run.snapshot_id = snapshot.id
        conversation_id = run.conversation_id
        await session.commit()
    captured: list[Any] = []

    async def capturing_factory(request: Any) -> Any:
        captured.append(request)
        return await executor_factory(request)

    request = RunRequest(
        agent_id=tenant.agent_id,
        platform_user_id=tenant.platform_user_id,
        conversation_id=conversation_id,
        channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        message=MessageInput(
            id=f"msg-{uuid.uuid4()}",
            type="attachment",
            text="补充一句",
            attachments=[
                AttachmentRef(
                    storage_key="inbound/resume/0",
                    kind="DOCUMENT",
                    media_type="text/plain",
                    size=12,
                    filename="补充.txt",
                    checksum="sha256:" + "c" * 64,
                    source_channel="WECOM",
                )
            ],
        ),
    )
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            executor_factory=capturing_factory,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(request, tenant.tenant_id)
        events = [event async for event in started.events]
    assert events[0].data["resumed"] is True

    # ① 附件行落在**这个 Run** 上（与文本、事件同一事务）
    async with get_session_factory()() as session:
        rows = (await session.scalars(select(Artifact).where(Artifact.run_id == run_id))).all()
        assert [row.storage_key for row in rows] == ["inbound/resume/0"]

        # ② 事件载荷带上附件（历史装配据此渲染文本引用，不必回查产物表）
        event = (
            await session.scalars(
                select(CanonicalEvent)
                .where(
                    CanonicalEvent.run_id == run_id,
                    CanonicalEvent.event_type == "USER_MESSAGE",
                )
                .order_by(CanonicalEvent.seq.desc())
                .limit(1)
            )
        ).one()
    assert event.payload_json["text"] == "补充一句"
    assert [item["artifact_id"] for item in event.payload_json["attachments"]] == [str(rows[0].id)]

    # ③ 执行器看到的当前消息里带着它，且当前消息身份是这次答复而不是原 Run 的输入
    assert captured, "自动 resume 必须真的起执行器"
    content = captured[-1].input_content
    assert content is not None and "补充.txt" in str(content)


# --- TASK-003: `/new` 后「当前会话」解析（用户最近发言口径） -------------------------


async def _seed_conversation(tenant: TenantContext) -> uuid.UUID:
    """真实落一个会话行（`/new` 的产品路径是 `create_conversation`，此处只要空会话）。"""
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=ENTRY_ID,
        )
        session.add(conversation)
        await session.commit()
        return conversation.id


async def _append_event(
    tenant: TenantContext,
    conversation_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    """独立事务追加事件（真实 `EventWriter`）：`_next_seq` 会 bump 该会话的 `update_time`。"""
    async with get_session_factory()() as session:
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            run_id=uuid.uuid4(),
            event_type=event_type,
            payload=payload,
        )
        await session.commit()


def _resolution_service(session: AsyncSession, fake_resolve: FakeResolveClient) -> RunService:
    return RunService(
        session,
        fake_resolve,
        "instance-a",
        NullPlatformSettingsClient(),
        supervisor=ExecutionSupervisor(),
    )


async def test_new_conversation_resolves_in_parallel_outside_transaction_and_skips_replay(
    tenant: TenantContext, fake_resolve: FakeResolveClient,
) -> None:
    barrier = asyncio.Barrier(2)

    class Settings(NullPlatformSettingsClient):
        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
            assert not session.in_transaction()
            await asyncio.wait_for(barrier.wait(), timeout=5)
            return await super().fetch_snapshot(tenant_id=tenant_id, trace_id=trace_id)

    class Resolver(FakeResolveClient):
        async def resolve(
            self, request: ResolveDefinitionRequest, *, tenant_id: str, trace_id: str = ""
        ) -> ResolveDefinitionResponse:
            assert not session.in_transaction()
            await asyncio.wait_for(barrier.wait(), timeout=5)
            return await super().resolve(request, tenant_id=tenant_id, trace_id=trace_id)

    resolver = Resolver(fake_resolve.response)
    channel = ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1")
    ids = []
    for _ in range(2):
        async with get_session_factory()() as session:
            service = RunService(
                session, resolver, "instance-a", Settings(), supervisor=ExecutionSupervisor()
            )
            row = await service.create_conversation(
                tenant.agent_id, tenant.platform_user_id, tenant.tenant_id, "new-parallel", channel=channel
            )
            ids.append(row.id)
    assert ids[0] == ids[1] and len(resolver.calls) == 1


async def test_resolve_conversation_keeps_new_conversation_when_background_event_bumps_old(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[TASK-003] 旧会话的后台 append 不得把 `/new` 出的新会话顶掉。

    后台收尾向旧会话写 `MEMORY_CONSOLIDATED` 时，`EventWriter._next_seq` 会 bump 旧会话的
    `conversation.update_time`；解析若按 `update_time` 取「最新会话」，下一条入站（WS 不带
    会话指针）就落回旧会话。解析口径必须是**用户最近发言**，而不是任意事件的更新时间。
    """
    conversation_a = await _seed_conversation(tenant)
    await _append_event(tenant, conversation_a, "USER_MESSAGE", {"text": "第一句"})
    async with get_session_factory()() as session:
        conversation_b = await _resolution_service(session, fake_resolve).create_conversation(
            tenant.agent_id,
            tenant.platform_user_id,
            tenant.tenant_id,
            idempotency_key="new-1",
            channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        )
        b_id = conversation_b.id
    await _append_event(tenant, conversation_a, "MEMORY_CONSOLIDATED", {"summary": "后台收尾"})

    async with get_session_factory()() as session:
        old = await session.get(Conversation, conversation_a)
        fresh = await session.get(Conversation, b_id)
        assert old is not None and fresh is not None
        assert old.update_time > fresh.create_time, "前提：后台事件 bump 的 update_time 已越过新会话"
        resolved, _ = await _resolution_service(session, fake_resolve)._resolve_conversation(
            _request(tenant, "下一条"), tenant.tenant_id
        )
    assert resolved.id == b_id


async def test_resolve_conversation_falls_back_to_create_time_without_user_messages(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[TASK-003] 没有用户发言的会话按 `create_time` 排序，系统事件不得改变解析结果。

    ① 只有旧会话 A、且从未有用户发言 ⇒ 解析回落到 `create_time`：取 A 本身，而不是再造一行；
    ② A 被系统事件 bump 了 `update_time`、新会话 B 同样没有用户发言但创建更晚 ⇒ 必须得到 B。
    """
    conversation_a = await _seed_conversation(tenant)
    async with get_session_factory()() as session:
        resolved, _ = await _resolution_service(session, fake_resolve)._resolve_conversation(
            _request(tenant, "下一条"), tenant.tenant_id
        )
        assert resolved.id == conversation_a, "无用户发言时回落 create_time：既有会话不得被替换成新行"

    async with get_session_factory()() as session:
        conversation_b = await _resolution_service(session, fake_resolve).create_conversation(
            tenant.agent_id,
            tenant.platform_user_id,
            tenant.tenant_id,
            idempotency_key="new-2",
            channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        )
        b_id = conversation_b.id
    await _append_event(tenant, conversation_a, "RUN_FAILED", {"error_code": "RUN_ABANDONED"})

    async with get_session_factory()() as session:
        resolved, _ = await _resolution_service(session, fake_resolve)._resolve_conversation(
            _request(tenant, "下一条"), tenant.tenant_id
        )
    assert resolved.id == b_id


async def test_resolve_conversation_sticks_to_conversation_that_received_user_message(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[TASK-003] 新会话 B 收到用户消息后仍解析到 B；旧会话再被系统事件 bump 也不改变。"""
    conversation_a = await _seed_conversation(tenant)
    await _append_event(tenant, conversation_a, "USER_MESSAGE", {"text": "第一句"})
    async with get_session_factory()() as session:
        conversation_b = await _resolution_service(session, fake_resolve).create_conversation(
            tenant.agent_id,
            tenant.platform_user_id,
            tenant.tenant_id,
            idempotency_key="new-3",
            channel=ChannelContext(type="WECOM", entry_id=ENTRY_ID, bot_id="bot-1"),
        )
        b_id = conversation_b.id
    await _append_event(tenant, conversation_a, "MEMORY_CONSOLIDATED", {"summary": "后台收尾"})
    await _append_event(tenant, b_id, "USER_MESSAGE", {"text": "第二句"})

    async with get_session_factory()() as session:
        resolved, _ = await _resolution_service(session, fake_resolve)._resolve_conversation(
            _request(tenant, "下一条"), tenant.tenant_id
        )
        assert resolved.id == b_id

    # 旧会话再被后台事件 bump：解析仍取「用户最近发言」的 B
    await _append_event(tenant, conversation_a, "MEMORY_CONSOLIDATED", {"summary": "二次收尾"})
    async with get_session_factory()() as session:
        resolved, _ = await _resolution_service(session, fake_resolve)._resolve_conversation(
            _request(tenant, "再下一条"), tenant.tenant_id
        )
        assert resolved.id == b_id


async def test_cancel_probe_throttles_pg_and_honours_hint() -> None:
    """取消探测：PG 只按兜底间隔读；Redis 提示命中立即用 PG 确认（DB 仍是权威）。"""
    from muad_agent_runtime.application.run_service import _CancelProbe

    db_calls: list[bool] = []
    hint = {"set": False}
    verdict = {"cancelled": False}

    async def check_db() -> bool:
        db_calls.append(True)
        return verdict["cancelled"]

    async def hint_set() -> bool:
        return hint["set"]

    probe = _CancelProbe(hint_set=hint_set, check_db=check_db, fallback_sec=1000.0)
    assert await probe.check() is False  # 首次立即核对 PG
    assert len(db_calls) == 1
    assert await probe.check() is False  # 兜底间隔内不打 PG
    assert len(db_calls) == 1
    hint["set"] = True
    verdict["cancelled"] = True
    assert await probe.check() is True  # 提示命中：立即由 PG 确认
    assert len(db_calls) == 2


async def test_process_admission_gate_bounds_concurrency() -> None:
    """准入闸门按事件循环共享：同时进入的准入数不超过上限（其余在 asyncio 排队）。"""
    from muad_agent_runtime.application import run_service as rs

    rs._process_admission_gates.clear()
    gate = rs.process_admission_gate(limit=2)
    active = 0
    peak = 0

    async def work() -> None:
        nonlocal active, peak
        async with gate:
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(work() for _ in range(6)))
    assert peak == 2
    assert rs.process_admission_gate(limit=2) is gate  # 同循环复用同一实例
    rs._process_admission_gates.clear()

def test_no_progress_maps_to_run_no_progress() -> None:
    """同一工具失败打到阈值：终态码必须是 RUN_NO_PROGRESS（目录里有专门文案）。"""
    from muad_agent_runtime.application.run_service import RunnerNoProgress, _error_code_for

    assert _error_code_for(RunnerNoProgress("identical failures")) == "RUN_NO_PROGRESS"


async def test_published_draft_only_appends_run_terminal(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    run_id = await _insert_run(tenant, status="RUNNING")
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        submission = RunSubmission(
            tenant_id=tenant.tenant_id, actor_user_id=tenant.platform_user_id, run_id=run.id,
            conversation_id=run.conversation_id, endpoint="CREATE", idempotency_key=uuid.uuid4().hex,
            request_fingerprint="draft",
        )
        session.add(submission)
        await session.flush()
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id, conversation_id=run.conversation_id, run_id=run_id,
            event_type="ASSISTANT_MESSAGE", stream_type="message.completed",
            payload={"text": "待确认", "draft_id": str(uuid.uuid4())},
        )
        service = RunService(
            session, fake_resolve, "instance-a", NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        completed_at = datetime.now(UTC)
        await service._append_success_terminal(
            session, row=run, target=RunStatus.COMPLETED, now=completed_at,
            locale=None, final_text=None, submission_id=submission.id,
        )
        await session.flush()
        assert await session.scalar(
            select(Conversation.last_message_at).where(Conversation.id == run.conversation_id)
        ) == completed_at
        types = await session.scalars(
            select(CanonicalEvent.event_type)
            .where(CanonicalEvent.run_id == run_id)
            .order_by(CanonicalEvent.seq)
        )
        assert list(types) == ["ASSISTANT_MESSAGE", "RUN_COMPLETED"]


async def test_repeated_preview_text_is_replaced_with_a_short_prompt(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    """工具已发布的预览被模型逐字复述时，最终正文收成一句确认提示。"""
    from muad_api.activity_messages import activity_messages

    run_id = await _insert_run(tenant, status="RUNNING")
    activity = activity_messages("zh-CN")
    preview_text = (
        activity.fixed("schedule_draft_preview_title")
        + "\n\n执行内容：该做周复盘了（每周四晚上 21:00）。"
    )
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            event_type="ASSISTANT_MESSAGE",
            stream_type="message.completed",
            payload={"text": preview_text, "draft_id": str(uuid.uuid4())},
        )
        await session.commit()

    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        run = await session.get(RunRecord, run_id)
        assert run is not None
        replaced = await service._drop_repeated_preview(run, preview_text)
        untouched = await service._drop_repeated_preview(run, preview_text + "\n补充一句")

    assert replaced == activity.fixed("schedule_draft_preview_sent")
    assert untouched.endswith("补充一句")


async def _record_submission_language(
    session: AsyncSession, run: RunRecord, *, user_text: str, locale: str | None,
) -> uuid.UUID:
    submission = RunSubmission(
        tenant_id=run.tenant_id, actor_user_id=run.user_id, run_id=run.id,
        conversation_id=run.conversation_id, endpoint="create-run", idempotency_key=uuid.uuid4().hex,
        request_fingerprint="finalization",
    )
    session.add(submission)
    await session.flush()
    submission.first_seq = await EventWriter(session).append(
        tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
        submission_id=submission.id, event_type="USER_MESSAGE", payload={"text": user_text},
    )
    if locale is not None:
        assert await freeze_reply_locale(session, run, submission.id, locale) == locale
    return submission.id


@pytest.mark.parametrize(
    ("user_text", "locale", "frozen", "expected"),
    [
        ("3", "en-US", "zh-CN", "The run exceeded its deadline"),
        ("3", "zh-CN", "en-US", "超过期限"),
        ("Please answer in English.", None, "zh-CN", "The run exceeded its deadline"),
        ("3", None, "en-US", "The run exceeded its deadline"),
    ],
    ids=["saved-english", "saved-chinese", "early-instruction", "early-default"],
)
async def test_deadline_uses_the_submission_language_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient, user_text: str, locale: str | None,
    frozen: str, expected: str,
) -> None:
    factory = get_session_factory()
    run_id = await _insert_run(tenant, "RUNNING")
    async with factory() as session, session.begin():
        run = await session.get(RunRecord, run_id)
        assert run is not None
        snapshot = build_snapshot(
            tenant_id=tenant.tenant_id, resolved=fake_resolve.response,
            execution=ExecutionDefaults(locale=frozen),
        )
        session.add(snapshot)
        await session.flush()
        run.snapshot_id = snapshot.id
        run.input_text = user_text
        await session.flush()
        submission_id = await _record_submission_language(session, run, user_text=user_text, locale=locale)
    now = datetime.now(UTC) + timedelta(minutes=5)
    assert await expire_run(factory, tenant_id=tenant.tenant_id, run_id=run_id, now=now)
    assert not await expire_run(factory, tenant_id=tenant.tenant_id, run_id=run_id, now=now)

    async with factory() as session:
        rows = await session.scalars(
            select(CanonicalEvent).where(
                CanonicalEvent.tenant_id == tenant.tenant_id,
                CanonicalEvent.run_id == run_id,
                CanonicalEvent.submission_id == submission_id,
                CanonicalEvent.event_type.in_(("RUN_FAILED", "ASSISTANT_MESSAGE")),
            ).order_by(CanonicalEvent.seq)
        )
        message, terminal = rows.all()
    text = terminal.payload_json["final_text"]
    assert terminal.payload_json["error_code"] == "RUN_DEADLINE_EXCEEDED"
    assert expected in text
    assert message.payload_json["text"] == text


@pytest.mark.parametrize(
    ("locale", "body", "title", "detail"),
    [
        ("zh-CN", "已完成。", "补充说明", "权限不足"),
        (
            "zh-CN",
            "A partial report was generated successfully for the available period.",
            "补充说明",
            "权限不足",
        ),
        ("en-US", "已完成本次查询，文件保存在 报告.csv。", "Additional note:", "permission denied"),
    ],
)
async def test_append_pending_failure_wires_disclosure_and_dedup(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    locale: str,
    body: str,
    title: str,
    detail: str,
) -> None:
    run_id = await _insert_run(tenant, "RUNNING")
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        submission_id = await _record_submission_language(session, run, user_text="3", locale=locale)
        run.status = RunStatus.COMPLETED
        await session.commit()
        service = RunService(
            session, fake_resolve, "instance-a", NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        snapshot = TerminationSnapshot(
            status="COMPLETED",
            failure_state=FailureState(
                pending_ordinary_failure=FailureEvidence(
                    tool="execute",
                    tool_call_id="c1",
                    status="FAILED",
                    code="SKILL_EXECUTION_FAILED",
                    message="平台取数失败",
                    failure_layer="CONTENT",
                    evidence_preview=(
                        '{"error": {"code": "SKILL_EXECUTION_FAILED", '
                        '"message": "平台取数失败", '
                        '"platform": {"code": "9002", "message": "权限不足"}}}'
                    ),
                )
            ),
        )

        text = await service._append_pending_failure(run, snapshot, body, submission_id=submission_id)
        assert text.startswith(body + "\n\n")
        assert text.count(title) == 1
        assert "9002" in text
        assert detail in text

        again = await service._append_pending_failure(run, snapshot, text, submission_id=submission_id)
        assert again == text


async def test_terminal_attachments_pick_latest_output_and_exclude_explicit(
    tenant: TenantContext,
) -> None:
    """每个逻辑文件只挂最新版本；已显式发布/结果未知的产物不再由终态补发。"""
    run_id = await _insert_run(tenant, "COMPLETED")
    logical = uuid.uuid4()
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        old = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run_id,
            task_id=None,
            conversation_id=run.conversation_id,
            artifact_type="OUTPUT",
            logical_file_id=logical,
            version=1,
            storage_key="runs/report-v1.txt",
            media_type="text/plain",
            size=1,
            checksum="sha256:" + "a" * 64,
            metadata_json={},
        )
        new = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run_id,
            task_id=None,
            conversation_id=run.conversation_id,
            artifact_type="OUTPUT",
            logical_file_id=logical,
            version=2,
            storage_key="runs/report-v2.txt",
            media_type="text/plain",
            size=2,
            checksum="sha256:" + "b" * 64,
            metadata_json={},
        )
        explicit = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run_id,
            task_id=None,
            conversation_id=run.conversation_id,
            artifact_type="OUTPUT",
            logical_file_id=uuid.uuid4(),
            version=1,
            storage_key="runs/explicit.txt",
            media_type="text/plain",
            size=3,
            checksum="sha256:" + "c" * 64,
            metadata_json={},
        )
        unknown_explicit = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run_id,
            task_id=None,
            conversation_id=run.conversation_id,
            artifact_type="OUTPUT",
            logical_file_id=uuid.uuid4(),
            version=1,
            storage_key="runs/unknown-explicit.txt",
            media_type="text/plain",
            size=4,
            checksum="sha256:" + "d" * 64,
            metadata_json={},
        )
        session.add_all([old, new, explicit, unknown_explicit])
        await session.flush()
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            event_type="ARTIFACT_CREATED",
            payload={"artifact_id": str(explicit.id)},
            artifact_id=explicit.id,
        )
        session.add(
            MessageDelivery(
                tenant_id=tenant.tenant_id,
                owner_type="RUN",
                owner_id=run_id,
                message_key=f"run:{run_id}:artifact:{unknown_explicit.id}",
                kind="ARTIFACT",
                target_key="WECOM:test",
                payload_json={
                    "attachments": [{"artifact_id": str(unknown_explicit.id)}]
                },
                status="UNKNOWN",
                attempt_count=1,
            )
        )
        await session.commit()

    async with get_session_factory()() as session:
        attachments = await RunService._run_output_attachments(
            object.__new__(RunService),
            session,
            tenant_id=tenant.tenant_id,
            run_id=run_id,
        )
    assert [item["artifact_id"] for item in attachments] == [str(new.id)]
    assert attachments[0]["checksum"] == new.checksum


class _HeartbeatSubject:
    """只复用 RunService 心跳方法的最小主体，避免为每次心跳重试拉起完整服务。"""

    _renew_lease_loop = RunService._renew_lease_loop
    _renew_lease_round = RunService._renew_lease_round
    _wait_renew_attempt = RunService._wait_renew_attempt
    _renew_error_outcome = RunService._renew_error_outcome
    _cancel_renew_task = RunService._cancel_renew_task

    def __init__(self, renew: Any) -> None:
        self._settings = SimpleNamespace(run_heartbeat_sec=0.01, run_lease_sec=60)
        self.renew = renew
        self.calls = 0

    async def _renew_lease(self, run: Any, *, deadline: float | None = None) -> bool:
        self.calls += 1
        return await self.renew(run)


def test_transient_db_error_classification() -> None:
    from sqlalchemy.exc import DisconnectionError, InterfaceError

    assert is_transient_db_error(OperationalError("stmt", {}, Exception("db down"))) is False
    assert is_transient_db_error(InterfaceError("stmt", {}, Exception("bad"))) is False
    assert is_transient_db_error(IntegrityError("stmt", {}, Exception("dup"))) is False
    assert is_transient_db_error(ExecutionLeaseLost("lost")) is False
    assert is_transient_db_error(RuntimeError("business")) is False
    assert is_transient_db_error(TimeoutError("pool wait")) is False
    assert is_transient_db_error(DisconnectionError("disconnected")) is True
    assert is_transient_db_error(ConnectionResetError("reset")) is True

    class _CannotConnectNowError(Exception):
        sqlstate = "57P03"
    _CannotConnectNowError.__module__ = "asyncpg.exceptions"
    _CannotConnectNowError.__name__ = "CannotConnectNowError"
    assert is_transient_db_error(_CannotConnectNowError("recovery")) is True


async def test_terminal_fast_retry_retries_transient_once_and_returns() -> None:
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DisconnectionError("db down")
        return "ok"

    result = await run_terminal_once_with_fast_retry(
        operation, run_id=uuid.uuid4(), operation_name="test"
    )

    assert result == "ok" and calls == 2


async def test_terminal_fast_retry_success_and_failure_share_one_retry() -> None:
    calls = 0

    async def always_transient() -> str:
        nonlocal calls
        calls += 1
        raise DisconnectionError("db down")

    with pytest.raises(DisconnectionError):
        await run_terminal_once_with_fast_retry(
            always_transient, run_id=uuid.uuid4(), operation_name="test"
        )
    assert calls == 2, "连续瞬时失败最多一次快速重试"

    for error in (RuntimeError("business"), ExecutionLeaseLost("lost")):
        calls = 0

        async def non_transient(bound_error: Exception = error) -> str:
            nonlocal calls
            calls += 1
            raise bound_error

        with pytest.raises(type(error)):
            await run_terminal_once_with_fast_retry(
                non_transient, run_id=uuid.uuid4(), operation_name="test"
            )
        assert calls == 1, f"{type(error).__name__} 不得重试"


async def test_terminal_fast_retry_budget_covers_slow_cancellation_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(run_service_module, "_DB_RECOVERY_TOTAL_BUDGET_SEC", 0.4)
    monkeypatch.setattr(run_service_module, "_DB_RECOVERY_CLEANUP_RESERVE_SEC", 0.2)
    calls = 0
    cleaned_up = False

    async def slow_cancel_cleanup() -> str:
        nonlocal calls, cleaned_up
        calls += 1
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.15)
            cleaned_up = True
            raise
        return "never"

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await run_terminal_once_with_fast_retry(
            slow_cancel_cleanup, run_id=uuid.uuid4(), operation_name="test"
        )
    elapsed = time.monotonic() - started

    assert calls == 1
    assert cleaned_up is True
    assert 0.34 <= elapsed <= 0.48, (
        f"预算必须为取消清理预留时间且总耗时受总预算约束：{elapsed:.3f}s"
    )

async def test_terminal_fast_retry_does_not_retry_pool_saturation() -> None:
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    calls = 0

    async def saturated() -> str:
        nonlocal calls
        calls += 1
        raise PoolTimeout("connection pool timeout")

    started = time.monotonic()
    with pytest.raises(PoolTimeout):
        await run_terminal_once_with_fast_retry(
            saturated, run_id=uuid.uuid4(), operation_name="test"
        )
    assert calls == 1
    assert time.monotonic() - started < 0.2


async def test_heartbeat_transient_retry_succeeds_without_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_RETRY_SEC", 0.01)
    lifecycle = ExecutionLifecycle()
    failures = 0

    async def renew(_run: Any) -> bool:
        nonlocal failures
        if failures == 0:
            failures += 1
            raise DisconnectionError("db down")
        return True

    subject = _HeartbeatSubject(renew)
    run = SimpleNamespace(id=uuid.uuid4())
    task = asyncio.create_task(subject._renew_lease_loop(run, lifecycle=lifecycle))
    try:
        await asyncio.sleep(0.08)
        assert task.done() is False
        assert lifecycle.stop_reason is None
        assert subject.calls >= 2, "瞬时故障后应快速恢复续租"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_heartbeat_persistent_failure_is_bounded_and_stops_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_RETRY_SEC", 0.01)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_BUDGET_SEC", 0.2)
    lifecycle = ExecutionLifecycle()
    subject = _HeartbeatSubject(_always_raises_db)
    execution_task = asyncio.create_task(asyncio.sleep(30))
    started = time.monotonic()
    await asyncio.wait_for(
        subject._renew_lease_loop(
            SimpleNamespace(id=uuid.uuid4()),
            lifecycle=lifecycle,
            execution_task=execution_task,
        ),
        timeout=0.5,
    )
    elapsed = time.monotonic() - started
    assert subject.calls == 2, "心跳重试次数必须有界且不形成重试风暴"
    assert lifecycle.stop_reason is ExecutionStopReason.HEARTBEAT_EXHAUSTED
    assert execution_task.cancelling() > 0
    with pytest.raises(asyncio.CancelledError):
        await execution_task
    assert elapsed < 0.45


async def _always_raises_db(_run: Any) -> bool:
    raise DisconnectionError("db down")


async def test_heartbeat_non_transient_error_does_not_retry() -> None:
    lifecycle = ExecutionLifecycle()
    subject = _HeartbeatSubject(_always_raises_business)
    execution_task = asyncio.create_task(asyncio.sleep(30))
    await asyncio.wait_for(
        subject._renew_lease_loop(
            SimpleNamespace(id=uuid.uuid4()),
            lifecycle=lifecycle,
            execution_task=execution_task,
        ),
        timeout=0.5,
    )
    assert subject.calls == 1
    assert lifecycle.stop_reason is ExecutionStopReason.HEARTBEAT_EXHAUSTED
    assert execution_task.cancelling() > 0
    with pytest.raises(asyncio.CancelledError):
        await execution_task


async def _always_raises_business(_run: Any) -> bool:
    raise RuntimeError("not transient")


async def test_heartbeat_false_during_active_yield_or_terminal_does_not_cancel() -> None:
    for state in ("yield", "terminal"):
        lifecycle = ExecutionLifecycle()
        if state == "yield":
            lifecycle.mark_active_yield()
        else:
            assert lifecycle.claim_terminal_intent()

        async def denied(_run: Any) -> bool:
            return False

        subject = _HeartbeatSubject(denied)
        execution_task = asyncio.create_task(asyncio.sleep(30))
        try:
            await asyncio.wait_for(
                subject._renew_lease_loop(
                    SimpleNamespace(id=uuid.uuid4()),
                    lifecycle=lifecycle,
                    execution_task=execution_task,
                ),
                timeout=0.5,
            )
            assert lifecycle.stop_reason is None
            assert not execution_task.cancelled()
        finally:
            execution_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await execution_task


async def test_heartbeat_timeout_stops_business_before_db_cleanup_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_BUDGET_SEC", 0.15)
    monkeypatch.setattr(run_service_module, "_HEARTBEAT_RECOVERY_MAX_ATTEMPTS", 1)
    renew_started = asyncio.Event()
    cleanup_finished = asyncio.Event()
    business_stopped: list[float] = []

    async def slow_renew(_run: Any) -> bool:
        renew_started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
            cleanup_finished.set()
            raise
        return True

    async def business() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            business_stopped.append(time.monotonic())
            raise

    lifecycle = ExecutionLifecycle()
    subject = _HeartbeatSubject(slow_renew)
    execution_task = asyncio.create_task(business())
    loop_task = asyncio.create_task(
        subject._renew_lease_loop(
            SimpleNamespace(id=uuid.uuid4()),
            lifecycle=lifecycle,
            execution_task=execution_task,
        )
    )
    try:
        await asyncio.wait_for(renew_started.wait(), timeout=1)
        started = time.monotonic()
        async with asyncio.timeout(0.5):
            while not business_stopped:
                await asyncio.sleep(0.005)
        stop_delay = business_stopped[0] - started
        assert stop_delay <= 0.25, f"业务应在心跳硬预算耗尽时立即停止：{stop_delay:.3f}s"
        assert not cleanup_finished.is_set(), "业务停止不等待 DB 操作完成取消清理"
        assert lifecycle.stop_reason is ExecutionStopReason.HEARTBEAT_EXHAUSTED
        with pytest.raises(asyncio.CancelledError):
            await execution_task
        await asyncio.wait_for(loop_task, timeout=1)
        assert cleanup_finished.is_set()
    finally:
        for task in (loop_task, execution_task):
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task


async def test_heartbeat_defers_loss_decision_while_yield_transaction_in_progress() -> None:
    for outcome in ("commit", "rollback"):
        lifecycle = ExecutionLifecycle()
        lifecycle.begin_active_yield()

        async def denied(_run: Any) -> bool:
            return False

        subject = _HeartbeatSubject(denied)
        execution_task = asyncio.create_task(asyncio.sleep(30))
        loop_task = asyncio.create_task(
            subject._renew_lease_loop(
                SimpleNamespace(id=uuid.uuid4()),
                lifecycle=lifecycle,
                execution_task=execution_task,
            )
        )
        try:
            await asyncio.sleep(0.05)
            assert not loop_task.done(), "提交窗口内心跳必须暂缓失权裁决"
            assert lifecycle.stop_reason is None
            assert not execution_task.cancelled()
            if outcome == "commit":
                lifecycle.confirm_active_yield()
                await asyncio.wait_for(loop_task, timeout=0.5)
                assert lifecycle.active_yield is True
                assert lifecycle.stop_reason is None
                assert not execution_task.cancelled()
            else:
                lifecycle.abort_active_yield()
                await asyncio.wait_for(loop_task, timeout=0.5)
                assert lifecycle.active_yield is False
                assert lifecycle.stop_reason is ExecutionStopReason.LEASE_LOST
                assert execution_task.cancelling() > 0
                with pytest.raises(asyncio.CancelledError):
                    await execution_task
        finally:
            if not loop_task.done():
                loop_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await loop_task
            if not execution_task.done():
                execution_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await execution_task


async def test_heartbeat_false_while_executing_marks_lease_lost_and_cancels() -> None:
    lifecycle = ExecutionLifecycle()

    async def denied(_run: Any) -> bool:
        return False

    subject = _HeartbeatSubject(denied)
    execution_task = asyncio.create_task(asyncio.sleep(30))
    await asyncio.wait_for(
        subject._renew_lease_loop(
            SimpleNamespace(id=uuid.uuid4()),
            lifecycle=lifecycle,
            execution_task=execution_task,
        ),
        timeout=0.5,
    )
    assert lifecycle.stop_reason is ExecutionStopReason.LEASE_LOST
    assert execution_task.cancelling() > 0
    with pytest.raises(asyncio.CancelledError):
        await execution_task


async def test_finalize_wrapper_claims_single_terminal_intent(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _insert_run(tenant, "RUNNING")
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        attempts: list[str] = []

        async def always_transient(*_args: Any, **_kwargs: Any) -> Any:
            attempts.append("attempt")
            raise DisconnectionError("db down")

        monkeypatch.setattr(service, "_finalize_run_once", always_transient)
        monkeypatch.setattr(service, "_finalize_failed_once", always_transient)
        lifecycle = ExecutionLifecycle()
        token = bind_execution_lifecycle(lifecycle)
        try:
            with pytest.raises(DisconnectionError):
                await service._finalize_run(
                    await session.get(RunRecord, run_id), uuid.uuid4(), "done", agent_key="agent"
                )
            assert len(attempts) == 2
            assert lifecycle.terminal_intent is True
            with pytest.raises(ExecutionLeaseLost):
                await service._finalize_failed(
                    await session.get(RunRecord, run_id),
                    uuid.uuid4(),
                    RuntimeError("must not reclassify"),
                    agent_key="agent",
                )
            assert len(attempts) == 2, "已尝试过终态结算后不得再次结算"
        finally:
            reset_execution_lifecycle(token)


@pytest.mark.parametrize("blocked", [True, False])
async def test_pending_yield_cannot_extend_heartbeat_or_interrupt_cleanup(
    monkeypatch: pytest.MonkeyPatch, blocked: bool,
) -> None:
    from muad_agent_runtime.application import run_service as module

    monkeypatch.setattr(module, "_HEARTBEAT_RECOVERY_BUDGET_SEC", 0.05)
    lifecycle = ExecutionLifecycle()
    lifecycle.begin_active_yield()
    cleanup_started = asyncio.Event()
    cleaned = asyncio.Event()

    async def renew(_run: Any) -> bool:
        if not blocked:
            return False
        try:
            await asyncio.sleep(30)
        finally:
            cleanup_started.set()
            await asyncio.sleep(0.05)
            cleaned.set()
        return True

    async def execute() -> None:
        heartbeat = asyncio.create_task(_HeartbeatSubject(renew)._renew_lease_loop(
            SimpleNamespace(id=uuid.uuid4()), lifecycle=lifecycle,
            execution_task=asyncio.current_task(),
        ))
        try:
            await asyncio.sleep(30)
        finally:
            lifecycle.abort_active_yield()
            if blocked:
                await cleanup_started.wait()
            await lifecycle.stop_heartbeat(heartbeat)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(execute(), timeout=1)
    assert lifecycle.stop_reason == ExecutionStopReason.HEARTBEAT_EXHAUSTED
    assert cleaned.is_set() == blocked
