from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from muad_agent_worker.application.task_service import TaskService
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_agent_worker.infrastructure.wakeup_hint import NullWakeupNotifier
from muad_agent_worker.scheduler.service import TASK_DEADLINE_EXCEEDED, DeadlineSweeper
from muad_agent_worker.worker.executor import TaskExecutionError
from muad_agent_worker.worker.service import WorkerLoop
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_worker.conftest import TenantContext
from agent_worker.helpers import (
    RecordingExecutor,
    create_task_payload,
    fetch_events,
    fetch_task,
    persist_task,
    retry_safe_snapshot,
)

INSTANCE_ID = "test-worker:1"


class _CancellingExecutor:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def execute(self, task: TaskExecution) -> dict[str, object]:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(TaskExecution)
                .where(TaskExecution.id == task.id)
                .values(cancel_requested=True)
            )
        raise TaskExecutionError("STOP", "cancelled while running")


async def test_claim_sets_running_lease_and_completes(tenant: TenantContext) -> None:
    async with tenant.session_factory() as session:
        task = await TaskService(session, tenant.settings).create(
            create_task_payload(tenant, idempotency_key="claim-success")
        )
        await session.commit()
    executor = RecordingExecutor({"ok": True})
    loop = WorkerLoop(
        tenant.session_factory,
        tenant.settings,
        executor,
        instance_id=INSTANCE_ID,
    )
    claim_now = datetime.now(UTC)
    completed_id = await loop.run_once(now=claim_now)
    assert completed_id == task.id
    claimed = executor.calls[0]
    assert claimed.status == "RUNNING"
    assert claimed.attempt == 1
    assert claimed.lease_owner == INSTANCE_ID
    assert claimed.lease_until is not None
    assert claimed.lease_until > claim_now
    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "COMPLETED"
    assert refreshed.result_json == {"ok": True}
    assert refreshed.finished_at is not None
    assert refreshed.lease_owner is None
    assert refreshed.started_at is not None
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["QUEUED", "CLAIMED", "COMPLETED"]


async def test_claim_respects_not_before_and_cancel_requested(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    blocked = await persist_task(tenant, not_before=now + timedelta(minutes=5))
    cancelled = await persist_task(tenant, cancel_requested=True)
    executor = RecordingExecutor()
    loop = WorkerLoop(
        tenant.session_factory,
        tenant.settings,
        executor,
        instance_id=INSTANCE_ID,
    )
    assert await loop.run_once(now=now) is None
    assert executor.calls == []

    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == blocked.id)
            .values(not_before=now - timedelta(seconds=1))
        )
    claimed_id = await loop.run_once(now=now)
    assert claimed_id == blocked.id
    assert executor.calls[0].id == blocked.id
    still_queued = await fetch_task(tenant, cancelled.id)
    assert still_queued.status == "QUEUED"


async def test_failure_retries_with_exponential_backoff_then_fails(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant, max_attempts=3, not_before=now, execution_snapshot_json=retry_safe_snapshot()
    )
    executor = RecordingExecutor(error=TaskExecutionError("BOOM", "kaboom"))
    loop = WorkerLoop(
        tenant.session_factory,
        tenant.settings,
        executor,
        instance_id=INSTANCE_ID,
    )
    await loop.run_once(now=now)
    first = await fetch_task(tenant, task.id)
    assert first.status == "QUEUED"
    assert first.attempt == 1
    assert first.error_code == "BOOM"
    assert first.error_message == "kaboom"
    assert first.not_before == now + timedelta(seconds=5)

    second_now = first.not_before + timedelta(seconds=1)
    await loop.run_once(now=second_now)
    second = await fetch_task(tenant, task.id)
    assert second.status == "QUEUED"
    assert second.attempt == 2
    assert second.not_before == second_now + timedelta(seconds=10)

    third_now = second.not_before + timedelta(seconds=1)
    await loop.run_once(now=third_now)
    failed = await fetch_task(tenant, task.id)
    assert failed.status == "FAILED"
    assert failed.attempt == 3
    assert failed.error_code == "BOOM"
    assert failed.finished_at == third_now
    assert failed.lease_owner is None
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == [
        "CLAIMED",
        "QUEUED",
        "CLAIMED",
        "QUEUED",
        "CLAIMED",
        "FAILED",
    ]


async def test_failure_after_cancel_request_ends_cancelled(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    task = await persist_task(tenant, max_attempts=3, not_before=now)
    loop = WorkerLoop(
        tenant.session_factory,
        tenant.settings,
        _CancellingExecutor(tenant.session_factory),
        instance_id=INSTANCE_ID,
    )
    await loop.run_once(now=now)
    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "CANCELLED"
    assert refreshed.cancel_requested is True
    assert refreshed.finished_at is not None and refreshed.finished_at >= now
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["CLAIMED", "CANCELLED"]


async def test_reclaim_expired_lease(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=2,
        lease_owner="dead:1",
        lease_until=now - timedelta(seconds=5),
        started_at=now - timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    abandoned = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="dead:2",
        lease_until=now - timedelta(seconds=5),
        cancel_requested=True,
    )
    loop = WorkerLoop(
        tenant.session_factory,
        tenant.settings,
        instance_id=INSTANCE_ID,
    )
    reclaimed = await loop.reclaim_expired(now=now)
    assert reclaimed == 1
    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "QUEUED"
    assert refreshed.attempt == 2
    assert refreshed.lease_owner is None
    assert refreshed.lease_until is None
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["RECLAIMED"]
    # 已请求取消、持有者又崩溃：不 reclaim 重跑，直接收尾为 CANCELLED（不再卡到 deadline）。
    cancelled = await fetch_task(tenant, abandoned.id)
    assert cancelled.status == "CANCELLED"
    assert cancelled.finished_at == now
    assert cancelled.lease_owner is None
    assert [event.event_type for event in await fetch_events(tenant, abandoned.id)] == ["CANCELLED"]


async def test_sweep_deadlines_marks_failed(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    expired = await persist_task(tenant, deadline_at=now - timedelta(seconds=1))
    finished = await persist_task(
        tenant,
        status="COMPLETED",
        deadline_at=now - timedelta(hours=1),
        finished_at=now - timedelta(minutes=5),
    )
    sweeper = DeadlineSweeper(tenant.session_factory, tenant.settings)
    swept = await sweeper.sweep(now=now)
    assert swept == 1
    refreshed = await fetch_task(tenant, expired.id)
    assert refreshed.status == "FAILED"
    assert refreshed.error_code == TASK_DEADLINE_EXCEEDED
    assert refreshed.finished_at == now
    events = await fetch_events(tenant, expired.id)
    assert [event.event_type for event in events] == ["DEADLINE_EXCEEDED"]
    untouched = await fetch_task(tenant, finished.id)
    assert untouched.status == "COMPLETED"
    assert await fetch_events(tenant, finished.id) == []


class _FakeLoop:
    instances: list[_FakeLoop] = []
    maintenance_instances: list[_FakeLoop] = []
    sweep_instances: list[_FakeLoop] = []

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.started = asyncio.Event()
        self.stopped = False
        self.maintenance_started = asyncio.Event()
        self.maintenance_stopped = False
        self.sweep_started = asyncio.Event()
        self.sweep_stopped = False
        self._forever = asyncio.Event()
        self.closed = False
        _FakeLoop.instances.append(self)

    async def aclose(self) -> None:
        assert self.stopped and self.maintenance_stopped and self.sweep_stopped
        self.closed = True

    async def run_forever(self) -> None:
        self.started.set()
        try:
            await self._forever.wait()
        except asyncio.CancelledError:
            self.stopped = True
            raise

    async def run_fire_forever(self) -> None:
        """SchedulerLoop 的 v2 入口名（Fire 写入循环），行为与 run_forever 一致。"""
        await self.run_forever()

    async def run_sweep_forever(self) -> None:
        """补扫循环的 v2 入口名（异步结果/超时扫描），行为与 run_forever 一致。"""
        await self.run_forever()

    async def run_queue_depth_forever(self) -> None:
        """队列深度采样循环（RULE-worker-014）：与领取循环分开的一条后台任务。"""
        await self.run_forever()

    async def run_maintenance_forever(self) -> None:
        """独立维护循环（TASK-095）：与领取循环分开的一条后台任务，退出同样要停。"""
        _FakeLoop.maintenance_instances.append(self)
        self.maintenance_started.set()
        try:
            await self._forever.wait()
        except asyncio.CancelledError:
            self.maintenance_stopped = True
            raise

    async def run_async_sweep_forever(self) -> None:
        """异步结果补扫循环（TASK-020）：同样是独立后台任务，退出同样要停。"""
        _FakeLoop.sweep_instances.append(self)
        self.sweep_started.set()
        try:
            await self._forever.wait()
        except asyncio.CancelledError:
            self.sweep_stopped = True
            raise


class _FakeWorkspaceLoop:
    instances: list[_FakeWorkspaceLoop] = []

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.started = asyncio.Event()
        self.stopped = False
        self._forever = asyncio.Event()
        _FakeWorkspaceLoop.instances.append(self)

    async def run_forever(self) -> None:
        self.started.set()
        try:
            await self._forever.wait()
        except asyncio.CancelledError:
            self.stopped = True
            raise


class _FakeNotifier(NullWakeupNotifier):
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def loop_notifier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeNotifier:
    import muad_agent_worker.main as main_module

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    monkeypatch.setenv("ARTIFACT_ROOT", str(artifacts))
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspaces))

    _FakeLoop.instances = []
    _FakeLoop.maintenance_instances = []
    _FakeLoop.sweep_instances = []
    _FakeWorkspaceLoop.instances = []
    notifier = _FakeNotifier()
    monkeypatch.setattr(main_module, "WorkerLoop", _FakeLoop)
    monkeypatch.setattr(main_module, "SchedulerLoop", _FakeLoop)
    monkeypatch.setattr(main_module, "DeliveryLoop", _FakeLoop)
    monkeypatch.setattr(main_module, "WorkspaceMaintenanceLoop", _FakeWorkspaceLoop)

    async def fake_notifier(url: str | None, **_: object) -> _FakeNotifier:
        return notifier

    monkeypatch.setattr(main_module, "create_wakeup_notifier", fake_notifier)
    return notifier


async def test_b122_lifespan_runs_and_stops_all_background_loops(loop_notifier: _FakeNotifier) -> None:
    """真实 lifespan 启动各后台循环（含独立维护循环）；退出时全部取消并等待，无悬挂任务。"""
    import muad_agent_worker.main as main_module

    before = asyncio.all_tasks()

    async with main_module.app.router.lifespan_context(main_module.app):
        await asyncio.gather(*(loop.started.wait() for loop in _FakeLoop.instances))
        assert len(_FakeLoop.instances) == 3, "Worker/Scheduler/Delivery 各自独立循环"
        worker_fake = _FakeLoop.instances[0]
        await asyncio.wait_for(worker_fake.maintenance_started.wait(), timeout=5)
        assert _FakeLoop.maintenance_instances == [worker_fake], (
            "Worker 的回收维护循环是独立后台任务（TASK-095）"
        )
        await asyncio.wait_for(worker_fake.sweep_started.wait(), timeout=5)
        assert _FakeLoop.sweep_instances == [worker_fake], (
            "Worker 的异步结果补扫是独立后台任务（TASK-020）"
        )
        assert len(_FakeWorkspaceLoop.instances) == 1
        workspace_fake = _FakeWorkspaceLoop.instances[0]
        await asyncio.wait_for(workspace_fake.started.wait(), timeout=5)
        assert all(not loop.stopped for loop in _FakeLoop.instances)
        assert not worker_fake.maintenance_stopped
        assert not worker_fake.sweep_stopped
        assert not workspace_fake.stopped
        assert main_module.app.state.wakeup_notifier is loop_notifier
        assert main_module.app.state.workspace_maintenance is workspace_fake
        budgets = {item.name: item.stale_after_sec for item in main_module.app.state.loop_supervisor._loops}
        settings = main_module.app.state.settings
        assert budgets["worker.results"] >= (
            settings.async_tool_dispatch_timeout_sec + settings.async_tool_dispatch_poll_sec
            + settings.db_pool_timeout_sec
        )
        assert budgets["worker.claim"] >= settings.db_pool_timeout_sec + settings.worker_poll_interval_sec

    assert all(loop.stopped for loop in _FakeLoop.instances), "退出必须取消并等待后台任务"
    assert worker_fake.maintenance_stopped, "维护循环同样随退出停止"
    assert worker_fake.sweep_stopped, "补扫循环同样随退出停止"
    assert workspace_fake.stopped, "workspace 清理循环同样随退出停止"
    assert worker_fake.closed is True
    assert loop_notifier.closed is True
    leftover = [task for task in asyncio.all_tasks() - before if not task.done()]
    assert leftover == [], f"存在悬挂后台任务: {leftover}"


async def test_partial_wakeup_startup_closes_owned_notifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from muad_agent_worker import main

    notifier = _FakeNotifier()
    hosts = "node1:7000, node2:7000, node1:7000 "
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("REDIS_CLUSTER_SEEDS", hosts)

    async def create(url: str | None, *, mode: str, seeds: list[str]) -> _FakeNotifier:
        assert seeds == ["node1:7000", "node2:7000", "node1:7000"]
        return notifier

    async def fail(*args: object, **kwargs: object) -> None:
        raise OSError("listener failed")

    monkeypatch.setattr(main, "create_wakeup_notifier", create)
    monkeypatch.setattr(main, "create_wakeup_listener", fail)
    with pytest.raises(OSError, match="listener failed"):
        async with main.lifespan(main.app):
            pytest.fail("startup must fail")
    assert notifier.closed and main.app.state.settings is None


async def test_b122_lifespan_fails_fast_when_migrations_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """依赖未就绪（迁移目录缺失）时 lifespan 显式失败，不启动后台循环。"""
    import muad_agent_worker.main as main_module
    from muad_common import SharedSettings

    monkeypatch.setattr(
        main_module, "SharedSettings", lambda: SharedSettings(migrations_dir="/nonexistent/versions")
    )
    _FakeLoop.instances = []
    monkeypatch.setattr(main_module, "WorkerLoop", _FakeLoop)
    monkeypatch.setattr(main_module, "SchedulerLoop", _FakeLoop)
    monkeypatch.setattr(main_module, "DeliveryLoop", _FakeLoop)

    raised = False
    try:
        async with main_module.app.router.lifespan_context(main_module.app):
            pass
    except Exception:
        raised = True
    assert raised is True, "迁移缺失必须显式失败"
    assert _FakeLoop.instances == [], "失败时不得启动后台循环"


async def test_b122_readyz_uses_shared_probes_for_database_and_artifact_storage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """就绪探针来自 api-kit 共享原语：DB + Artifact/NFS 存储；Redis 只作 hint 详情。"""
    import muad_agent_worker.main as main_module
    from httpx import ASGITransport, AsyncClient

    # 干净检出没有仓库根的 .data；就绪断言用真实存在的临时挂载根，不依赖本地开发目录。
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))

    transport = ASGITransport(app=main_module.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")
    assert health.status_code == 200
    assert ready.status_code == 200
    assert ready.json()["data"]["status"] == "ready"

    monkeypatch.setenv("ARTIFACT_ROOT", "/nonexistent/artifact-root")
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        degraded = await client.get("/readyz")
    assert degraded.status_code == 503
    assert "artifact_storage" in degraded.json()["data"]["failed"]


async def test_b122_task_model_has_no_pod_or_user_binding() -> None:
    """Task/Schedule 不绑定 Pod 或用户会话：只有 lease_owner（实例租约）。"""
    from muad_agent_worker.infrastructure.models.task import TaskExecution, TaskSchedule

    task_columns = set(TaskExecution.__table__.columns.keys())
    assert "lease_owner" in task_columns
    for forbidden in ("pod", "pod_name", "hostname", "node_name", "session_id"):
        assert forbidden not in task_columns
    assert "actor_user_id" in task_columns and "tenant_id" in task_columns
    assert "lease_owner" not in set(TaskSchedule.__table__.columns.keys())


async def test_wakeup_hint_wakes_idle_listener_early(tenant: TenantContext) -> None:
    """`muad:task:wakeup` 有订阅方：真实 Redis 发布后，空闲 Worker 的 poll 等待提前结束。"""
    import asyncio
    import time

    from muad_agent_worker.infrastructure.wakeup_hint import (
        RedisWakeupListener,
        create_wakeup_listener,
        create_wakeup_notifier,
    )

    listener = await create_wakeup_listener(tenant.settings.redis_url)
    notifier = await create_wakeup_notifier(tenant.settings.redis_url)
    if not isinstance(listener, RedisWakeupListener):
        await listener.aclose()
        await notifier.aclose()
        raise AssertionError("REDIS_URL 未配置或不可达：该用例需要真实 Redis")
    try:
        await asyncio.sleep(0.3)  # 等订阅建立
        started = time.monotonic()
        waiter = asyncio.create_task(listener.wait(10))
        await asyncio.sleep(0.1)
        await notifier.notify()
        await asyncio.wait_for(waiter, timeout=5)
        assert time.monotonic() - started < 5
    finally:
        await listener.aclose()
        await notifier.aclose()
