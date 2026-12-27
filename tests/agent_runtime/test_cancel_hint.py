import uuid

import pytest
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure.cancel_hint import (
    CANCEL_HINT_TTL_SEC,
    CANCEL_HINT_VALUE,
    NullCancelHintStore,
    RedisCancelHintStore,
    create_cancel_hint_store,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Conversation, RunRecord
from muad_contracts import CancelSource
from redis.exceptions import ConnectionError as RedisConnectionError

from agent_runtime.conftest import FakeResolveClient, TenantContext
from tests.stop_command import stop_command

ENTRY_ID = uuid.uuid4()
THREAD_ID = "thread-cancel"


class StubRedisClient:
    def __init__(self, *, ping_ok: bool = True) -> None:
        self.calls: list[tuple[str, int, str]] = []
        self.closed = False
        self._ping_ok = ping_ok

    async def setex(self, name: str, time: int, value: str) -> bool:
        self.calls.append((name, time, value))
        return True

    async def ping(self) -> bool:
        if not self._ping_ok:
            raise RedisConnectionError("redis down")
        return True

    async def aclose(self) -> None:
        self.closed = True


class RecordingCancelHintStore:
    def __init__(self) -> None:
        self.run_ids: list[uuid.UUID] = []
        self.closed = False

    async def set(self, run_id: uuid.UUID) -> None:
        self.run_ids.append(run_id)

    async def is_set(self, run_id: uuid.UUID) -> bool:
        return False

    async def aclose(self) -> None:
        self.closed = True


class FailingCancelHintStore(RecordingCancelHintStore):
    """Redis 故障：set 抛错，取消不得因此失败（DB 为权威）。"""

    async def set(self, run_id: uuid.UUID) -> None:
        raise RedisConnectionError("redis down")


async def _insert_run(tenant: TenantContext, status: str) -> uuid.UUID:
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=ENTRY_ID,
            external_thread_id=THREAD_ID,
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
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
        )
        session.add(run)
        await session.commit()
        return run.id


async def test_redis_store_writes_setex_with_ttl_and_closes() -> None:
    client = StubRedisClient()
    store = RedisCancelHintStore(client)
    run_id = uuid.uuid4()

    await store.set(run_id)
    await store.aclose()

    assert client.calls == [(f"muad:run:cancel:{run_id}", CANCEL_HINT_TTL_SEC, CANCEL_HINT_VALUE)]
    assert client.closed is True


async def test_null_store_is_a_noop() -> None:
    store = NullCancelHintStore()

    await store.set(uuid.uuid4())
    await store.aclose()


async def test_create_returns_null_without_redis_url() -> None:
    store = await create_cancel_hint_store(None)
    assert isinstance(store, NullCancelHintStore)


async def test_create_falls_back_to_null_when_ping_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = StubRedisClient(ping_ok=False)

    with caplog.at_level("WARNING"):
        store = await create_cancel_hint_store("redis://cache:6379/0", client_factory=lambda url: client)

    assert isinstance(store, NullCancelHintStore)
    assert client.closed is True
    assert "cancel_hint_redis_unavailable" in caplog.text


async def test_create_returns_redis_store_when_ping_succeeds() -> None:
    client = StubRedisClient()

    store = await create_cancel_hint_store("redis://cache:6379/0", client_factory=lambda url: client)

    assert isinstance(store, RedisCancelHintStore)
    await store.set(uuid.uuid4())
    assert client.calls


async def test_cancel_running_run_writes_hint(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    run_id = await _insert_run(tenant, "RUNNING")
    hints = RecordingCancelHintStore()
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            cancel_hints=hints,
            supervisor=ExecutionSupervisor(),
        )
        await service.cancel_run(run_id, tenant.tenant_id)

    assert hints.run_ids == [run_id]


async def test_cancel_waiting_input_run_skips_hint(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    run_id = await _insert_run(tenant, "WAITING_INPUT")
    hints = RecordingCancelHintStore()
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            cancel_hints=hints,
            supervisor=ExecutionSupervisor(),
        )
        run = await service.cancel_run(run_id, tenant.tenant_id)

    assert run.status == "CANCELLED"
    assert hints.run_ids == []


async def test_cancel_terminal_run_is_idempotent_without_hint(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    run_id = await _insert_run(tenant, "COMPLETED")
    hints = RecordingCancelHintStore()
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            cancel_hints=hints,
            supervisor=ExecutionSupervisor(),
        )
        run = await service.cancel_run(run_id, tenant.tenant_id)

    assert run.status == "COMPLETED"
    assert hints.run_ids == []


async def test_cancel_active_writes_hint(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    run_id = await _insert_run(tenant, "RUNNING")
    hints = RecordingCancelHintStore()
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            cancel_hints=hints,
            supervisor=ExecutionSupervisor(),
        )
        from muad_agent_runtime.application.dto import CancelActiveRequest

        command = stop_command()
        await service.cancel_active(
            CancelActiveRequest(
                agent_id=tenant.agent_id, platform_user_id=tenant.platform_user_id, command=command,
                source=CancelSource(entry_id=ENTRY_ID, external_thread_id=THREAD_ID),
            ),
            tenant.tenant_id, command.key(tenant.tenant_id),
        )

    assert hints.run_ids == [run_id]


async def test_cancel_running_run_survives_hint_failure(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    """[B-120] Redis hint 写失败不阻塞取消：DB cancel_requested 仍为权威事实。"""
    run_id = await _insert_run(tenant, "RUNNING")
    hints = FailingCancelHintStore()
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-a",
            NullPlatformSettingsClient(),
            cancel_hints=hints,
            supervisor=ExecutionSupervisor(),
        )
        run = await service.cancel_run(run_id, tenant.tenant_id)

    assert run.status == "RUNNING"
    assert run.cancel_requested is True
    async with get_session_factory()() as session:
        flagged = await session.get(RunRecord, run_id)
        assert flagged is not None
        assert flagged.cancel_requested is True


class _ClusterStyleRedis:
    def __init__(self, hits: set[uuid.UUID]) -> None:
        self.hits = hits
        self.mget_nonatomic_calls: list[list[str]] = []
        self.mget_calls = 0

    async def mget_nonatomic(self, keys: list[str]) -> list[object]:
        self.mget_nonatomic_calls.append(keys)
        return [
            b"1" if key.rsplit(":", 1)[-1] in {str(item) for item in self.hits} else None
            for key in keys
        ]

    async def mget(self, keys: list[str]) -> list[object]:
        self.mget_calls += 1
        raise AssertionError("cluster client must use mget_nonatomic for multi-key reads")

    async def aclose(self) -> None:
        return None


async def test_redis_hint_many_uses_cluster_safe_mget_nonatomic() -> None:
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    client = _ClusterStyleRedis({first, third})
    store = RedisCancelHintStore(client)
    hits = await store.is_set_many([first, second, third, first])
    assert hits == {first, third}
    assert client.mget_calls == 0
    assert len(client.mget_nonatomic_calls) == 1
    assert len(client.mget_nonatomic_calls[0]) == 3
    assert await store.is_set_many([]) == set()
