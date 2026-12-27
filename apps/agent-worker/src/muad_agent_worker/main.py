from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass

import httpx
from fastapi import FastAPI
from muad_agent_core.adjudication.resolver import AdjudicationConfigResolver
from muad_agent_core.adjudication.startup import emit_startup_snapshot
from muad_agent_core.messages import configure_agent_messages
from muad_agent_core.sandbox import workspace_layout_from_settings
from muad_api import (
    database_readiness,
    install_api_foundation,
    install_health_probes,
    validate_startup,
)
from muad_api.platform_settings import ConsolePlatformSettingsClient
from muad_artifact_store import NfsArtifactStore
from muad_common import SharedSettings, split_cluster_seeds, workspace_policy_from_settings
from muad_common.db_counters import publish_db_counters
from muad_common.leader_election import LeaderElector, build_leader_elector
from muad_contracts import ScheduleStatus, TaskStatus
from muad_contracts.platform_settings import NullPlatformSettingsClient, PlatformSettingsClient
from muad_logging import configure_logging, get_logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from .api.admin_results import router as admin_results_router
from .api.admin_schedules import router as admin_schedules_router
from .api.admin_tasks import router as admin_tasks_router
from .api.executions import router as executions_router
from .api.human_interactions import router as human_interactions_router
from .api.runtime_operations import router as runtime_operations_router
from .api.schedule_drafts import router as schedule_drafts_router
from .api.schedules import router as schedules_router
from .api.task_center import router as task_center_router
from .api.tasks import router as tasks_router
from .application.ports import (
    NullChannelTargetsClient,
)
from .application.schedule_retention import ScheduleRetentionLoop
from .delivery.client import HttpWebchatInboxClient
from .delivery.message_outbox import TaskMessageOutboxLoop
from .delivery.message_outbox_client import HttpMessageOutboxClient
from .delivery.service import DeliveryLoop
from .infrastructure.cancel_hint import CancelHintStore, create_cancel_hint_store
from .infrastructure.channel_targets_client import ConsoleChannelTargetsClient
from .infrastructure.db import dispose_engine, get_engine, get_session_factory
from .infrastructure.http_clients import WorkerHttpPools, build_pool_client, build_worker_http_pools
from .infrastructure.models.task import TaskExecution, TaskSchedule
from .infrastructure.task_operation_client import DEFAULT_TIMEOUT_SEC as OPERATION_TIMEOUT_SEC
from .infrastructure.wakeup_hint import (
    RedisWakeupNotifier,
    WakeupListener,
    WakeupNotifier,
    create_wakeup_listener,
    create_wakeup_notifier,
)
from .metrics import (
    SCHEDULE_ACTIVE_COUNT_METRIC,
    SCHEDULE_NEEDS_ATTENTION_COUNT_METRIC,
    TASK_WAITING_EXTERNAL_COUNT_METRIC,
    TASK_WAITING_HUMAN_COUNT_METRIC,
    install_worker_metrics,
    record_gauge,
    record_loop_tick,
)
from .results.dispatcher import ResultDispatcher, ResultDispatchPolicy
from .scheduler.client import ConsoleResolveClient
from .scheduler.service import SchedulerLoop
from .worker.human_timeouts import HumanTimeoutLoop, HumanTimeoutSweeper
from .worker.leader_fallback import build_maintenance_fallback_engine
from .worker.service import WorkerLoop, default_instance_id
from .worker.supervision import LoopBody, LoopSupervisor
from .worker.workspace_maintenance import WorkspaceMaintenanceLoop

SERVICE_NAME = "muad-agent-worker"

configure_logging(SERVICE_NAME)
logger = get_logger("muad_agent_worker.main")


type _Close = Callable[[], Awaitable[None]]
type _Defer = Callable[[str, _Close], None]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = SharedSettings()
    configure_agent_messages(settings.agent_messages_file)
    emit_startup_snapshot(AdjudicationConfigResolver.resolve(), source="env")
    errors: list[Exception] = []

    async def attempt(label: str, operation: _Close) -> None:
        try:
            await operation()
        except Exception as exc:  # noqa: BLE001 - finish every shutdown resource
            logger.warning(
                "worker_shutdown_resource_close_failed",
                extra={"resource": label, "error_type": type(exc).__name__},
            )
            errors.append(exc)

    def defer(label: str, operation: _Close) -> None:
        stack.push_async_callback(attempt, label, operation)

    app.state.settings = settings
    try:
        async with AsyncExitStack() as stack:
            app.state.workspace_policy = workspace_policy_from_settings(settings)
            defer("engine", dispose_engine)
            await validate_startup(settings, get_engine(), None, migrations_dir=settings.migrations_dir)
            resources = await _open_resources(app, settings, defer)
            supervisor = _start_background(app, resources, defer)
            try:
                supervisor.start()
                counters = asyncio.create_task(_db_counters_loop(), name="worker.db_counters")
                try:
                    yield
                finally:
                    counters.cancel()
                    with suppress(asyncio.CancelledError):
                        await counters
            finally:
                await attempt("supervisor", supervisor.aclose)
    finally:
        _clear_resources(app)
    if errors:
        raise errors[0]


def _clear_resources(app: FastAPI) -> None:
    # 同进程重入不能借到上一轮已关闭的连接。
    app.state.platform_settings_client = NullPlatformSettingsClient()
    app.state.channel_targets_client = NullChannelTargetsClient()
    app.state.agentic_mcp = None
    app.state.http_pools = None
    app.state.maintenance_fallback_engine = None
    app.state.wakeup_notifier = None
    app.state.cancel_hints = None
    app.state.leader_elector = None
    app.state.settings = None


@dataclass(frozen=True, slots=True)
class _WorkerResources:
    settings: SharedSettings
    sessions: async_sessionmaker[AsyncSession]
    settings_client: PlatformSettingsClient
    pools: WorkerHttpPools
    mcp: httpx.AsyncClient
    cancel_hints: CancelHintStore
    notifier: WakeupNotifier
    listener: WakeupListener
    leader: LeaderElector
    fallback: AsyncEngine | None


async def _open_resources(app: FastAPI, settings: SharedSettings, defer: _Defer) -> _WorkerResources:
    url, mode = settings.redis_url, settings.redis_mode
    seeds = split_cluster_seeds(settings.redis_cluster_seeds)
    notifier = await create_wakeup_notifier(url, mode=mode, seeds=seeds)
    defer("wakeup_notifier", notifier.aclose)
    listener = await create_wakeup_listener(url, mode=mode, seeds=seeds)
    defer("wakeup_listener", listener.aclose)
    cancel_hints = await create_cancel_hint_store(url, mode=mode, seeds=seeds)
    defer("cancel_hints", cancel_hints.aclose)
    leader = build_leader_elector(url, mode=mode, seeds=seeds)
    defer("leader", leader.aclose)
    fallback = build_maintenance_fallback_engine(settings)
    if fallback is not None:
        defer("fallback_engine", fallback.dispose)
    pools = build_worker_http_pools(settings)
    defer("pools", pools.aclose)
    # MCP 的会话鉴权与默认头不能和其它业务复用。
    mcp = build_pool_client(settings, "egress")
    defer("agentic_mcp", mcp.aclose)
    target, token = settings.console_platform_url, settings.internal_service_token
    settings_client = ConsolePlatformSettingsClient(
        target, caller="worker", service_token=token, client=pools.control
    )
    defer("settings_client", settings_client.aclose)
    app.state.channel_targets_client = ConsoleChannelTargetsClient(target, pools.control, service_token=token)
    app.state.platform_settings_client = settings_client
    app.state.agentic_mcp = mcp
    app.state.http_pools = pools
    app.state.maintenance_fallback_engine = fallback
    app.state.leader_elector = leader
    app.state.cancel_hints = cancel_hints
    app.state.wakeup_notifier = notifier
    app.state.wakeup_mode = "redis" if isinstance(notifier, RedisWakeupNotifier) else "disabled"
    return _WorkerResources(
        settings, get_session_factory(), settings_client, pools, mcp,
        cancel_hints, notifier, listener, leader, fallback,
    )


async def _db_counters_loop() -> None:
    while True:
        publish_db_counters(record_gauge)
        await asyncio.sleep(1.0)


def _worker_loop(resources: _WorkerResources, owner: str) -> WorkerLoop:
    # 延迟导入：Agentic 装配会拉入 Kernel 与 artifact cache（后者导入即建目录）。
    from .infrastructure.task_artifact_client import TaskArtifactClient
    from .worker.assembly import build_agentic_executor

    settings = resources.settings
    artifacts = TaskArtifactClient(
        settings.agent_runtime_url,
        service_token=settings.internal_service_token,
        client=resources.pools.egress,
    )
    agentic = build_agentic_executor(
        settings=settings, sessions=resources.sessions, pools=resources.pools,
        mcp_http=resources.mcp, settings_client=resources.settings_client,
    )
    return WorkerLoop(
        resources.sessions, settings,
        cancel_hints=resources.cancel_hints,
        wakeup=resources.listener, notifier=resources.notifier,
        settings_client=resources.settings_client,
        agentic=agentic, operations=agentic.operations, artifacts=artifacts,
        instance_id=owner, leader=resources.leader, fallback_engine=resources.fallback,
    )


def _delivery_loops(
    resources: _WorkerResources,
) -> tuple[DeliveryLoop, TaskMessageOutboxLoop, ResultDispatcher]:
    settings, egress = resources.settings, resources.pools.egress
    url, token = settings.agent_runtime_url, settings.internal_service_token
    delivery = DeliveryLoop(
        resources.sessions, settings, settings_client=resources.settings_client,
        webchat_inbox=HttpWebchatInboxClient(url, egress, service_token=token),
        wakeup=resources.listener,
    )
    outbox = TaskMessageOutboxLoop(
        resources.sessions, HttpMessageOutboxClient(url, egress, service_token=token),
        settings, settings_client=resources.settings_client, wakeup=resources.listener,
    )
    results = _result_dispatcher(resources.sessions, egress, settings, wakeup=resources.listener)
    return delivery, outbox, results


def _start_background(app: FastAPI, resources: _WorkerResources, defer: _Defer) -> LoopSupervisor:
    settings, sessions, leader = resources.settings, resources.sessions, resources.leader
    owner = default_instance_id()
    worker = _worker_loop(resources, owner)
    defer("worker", worker.aclose)
    scheduler = SchedulerLoop(
        sessions,
        ConsoleResolveClient(
            settings.console_platform_url, resources.pools.control,
            service_token=settings.internal_service_token,
        ),
        settings, settings_client=resources.settings_client, leader=leader, owner=owner,
        wakeup=resources.listener, notifier=resources.notifier, fallback_engine=resources.fallback,
    )
    delivery, outbox, results = _delivery_loops(resources)
    human_timeouts = HumanTimeoutLoop(
        HumanTimeoutSweeper(sessions), interval_sec=settings.task_deadline_sweep_interval_sec,
        leader=leader, owner=owner, fallback_engine=resources.fallback,
    )
    retention = ScheduleRetentionLoop(
        sessions, resources.settings_client, tenant_id=settings.default_tenant_id,
        interval_sec=settings.run_reaper_interval_sec, leader=leader, owner=owner,
    )
    workspace = _workspace_maintenance(settings, sessions, leader=leader, owner=owner)
    supervisor = _supervisor(settings)
    _register_loops(
        supervisor, settings, worker=worker, scheduler=scheduler, delivery=delivery,
        message_outbox=outbox, results=results, human_timeouts=human_timeouts,
        retention=retention, workspace=workspace, session_factory=sessions,
    )
    app.state.worker_loop = worker
    app.state.scheduler_loop = scheduler
    app.state.delivery_loop = delivery
    app.state.message_outbox_loop = outbox
    app.state.result_dispatcher = results
    app.state.human_timeout_loop = human_timeouts
    app.state.schedule_retention_loop = retention
    app.state.workspace_maintenance = workspace
    app.state.loop_supervisor = supervisor
    return supervisor


def _supervisor(settings: SharedSettings) -> LoopSupervisor:
    return LoopSupervisor(
        check_interval_sec=settings.worker_supervision_interval_sec,
        restart_backoff_sec=settings.worker_loop_restart_backoff_sec,
        shutdown_timeout_sec=settings.worker_loop_shutdown_timeout_sec,
    )


def _register_loops(
    supervisor: LoopSupervisor,
    settings: SharedSettings,
    *,
    worker: WorkerLoop,
    scheduler: SchedulerLoop,
    delivery: DeliveryLoop,
    message_outbox: TaskMessageOutboxLoop,
    results: ResultDispatcher,
    human_timeouts: HumanTimeoutLoop,
    retention: ScheduleRetentionLoop,
    workspace: WorkspaceMaintenanceLoop | None,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """登记独立循环；每个循环的停顿判据取它**自己的**节拍，不从别的循环借。"""
    def add(name: str, body: LoopBody, interval: float, network: float = 0) -> None:
        # Include normal sleep, one pool wait and the complete in-flight call budget.
        budget = interval + settings.db_pool_timeout_sec + network
        supervisor.add(name, body, stale_after_sec=max(interval * settings.worker_loop_stale_factor, budget))

    pool_connect = settings.http_connect_timeout_sec + settings.http_pool_timeout_sec
    control = pool_connect + 2 * settings.control_http_read_timeout_sec
    delivery_wait = control + pool_connect + 2 * settings.egress_http_read_timeout_sec
    delivery_wait += settings.delivery_stream_wait_sec
    add("worker.claim", worker.run_forever, settings.worker_poll_interval_sec)
    add("worker.queue_depth", worker.run_queue_depth_forever, settings.worker_poll_interval_sec)
    add("worker.maintenance", worker.run_maintenance_forever, settings.run_reaper_interval_sec)
    # HTTPX scalar timeouts apply separately to pool, connect, write and read.
    add("worker.async_sweep", worker.run_async_sweep_forever,
        settings.worker_poll_interval_sec, 4 * OPERATION_TIMEOUT_SEC)
    add("worker.scheduler.fire", scheduler.run_fire_forever,
        settings.scheduler_poll_interval_sec, 2 * control)
    add("worker.scheduler.deadline", scheduler.run_sweep_forever, settings.scheduler_poll_interval_sec)
    add("worker.delivery", delivery.run_forever, settings.delivery_poll_interval_sec, delivery_wait)
    add("worker.message_outbox", message_outbox.run_forever,
        settings.delivery_poll_interval_sec, delivery_wait)
    add("worker.results", results.run_forever,
        settings.async_tool_dispatch_poll_sec, settings.async_tool_dispatch_timeout_sec)
    add("worker.human_timeouts", human_timeouts.run_forever, settings.task_deadline_sweep_interval_sec)
    add("worker.schedule_retention", retention.run_forever, settings.run_reaper_interval_sec)
    add(
        "worker.state_gauges",
        lambda: _task_state_gauges_loop(
            session_factory, settings.default_tenant_id, interval_sec=settings.scheduler_poll_interval_sec,
        ),
        settings.scheduler_poll_interval_sec,
    )
    if workspace is not None:
        add("worker.workspace.maintenance", workspace.run_forever, settings.run_reaper_interval_sec)


async def _task_state_gauges_loop(
    factory: async_sessionmaker[AsyncSession], tenant_id: str, *, interval_sec: float
) -> None:
    """周期发布状态 gauge：只读一次聚合，不随租户/资源数增长；失败可见并继续。"""
    while True:
        try:
            gauges = await _task_state_gauges(factory, tenant_id)
        except Exception:
            logger.exception("task_state_gauges_failed")
            record_loop_tick("worker.state_gauges", "failed")
        else:
            for name, value in gauges.items():
                record_gauge(name, float(value))
            record_loop_tick("worker.state_gauges", "ok")
        await asyncio.sleep(interval_sec)


async def _task_state_gauges(
    factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> dict[str, int]:
    """租户范围内的调度/等待计数；租户是必填谓词（共享库上不做全局计数）。"""
    async with factory() as session:
        schedule_active, needs_attention = (
            await session.execute(
                select(
                    func.count(TaskSchedule.id).filter(
                        TaskSchedule.status == ScheduleStatus.ACTIVE.value
                    ),
                    func.count(TaskSchedule.id).filter(
                        TaskSchedule.status == ScheduleStatus.NEEDS_ATTENTION.value
                    ),
                ).where(
                    TaskSchedule.tenant_id == tenant_id,
                    TaskSchedule.status.in_(
                        (ScheduleStatus.ACTIVE.value, ScheduleStatus.NEEDS_ATTENTION.value)
                    ),
                    TaskSchedule.is_deleted.is_(False),
                )
            )
        ).one()
        waiting_human, waiting_external = (
            await session.execute(
                select(
                    func.count(TaskExecution.id).filter(
                        TaskExecution.status == TaskStatus.WAITING_HUMAN.value
                    ),
                    func.count(TaskExecution.id).filter(
                        TaskExecution.status == TaskStatus.WAITING_EXTERNAL.value
                    ),
                ).where(
                    TaskExecution.tenant_id == tenant_id,
                    TaskExecution.status.in_(
                        (TaskStatus.WAITING_HUMAN.value, TaskStatus.WAITING_EXTERNAL.value)
                    ),
                    TaskExecution.is_deleted.is_(False),
                )
            )
        ).one()
    return {
        SCHEDULE_ACTIVE_COUNT_METRIC: int(schedule_active),
        SCHEDULE_NEEDS_ATTENTION_COUNT_METRIC: int(needs_attention),
        TASK_WAITING_HUMAN_COUNT_METRIC: int(waiting_human),
        TASK_WAITING_EXTERNAL_COUNT_METRIC: int(waiting_external),
    }


def _workspace_maintenance(
    settings: SharedSettings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    leader: LeaderElector | None = None,
    owner: str = "worker",
) -> WorkspaceMaintenanceLoop | None:
    """workspace 根未挂载时不得启用清理（PRD：PVC 须同时挂 Runtime/Worker）。"""
    layout = workspace_layout_from_settings(settings)
    if not layout.root.is_dir():
        logger.warning(
            "workspace_cleanup_disabled_root_missing",
            extra={"workspace_root": str(layout.root)},
        )
        return None
    return WorkspaceMaintenanceLoop(
        session_factory,
        layout,
        interval_sec=settings.run_reaper_interval_sec,
        leader=leader,
        owner=owner,
    )


def _result_dispatcher(
    factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    settings: SharedSettings,
    *,
    wakeup: WakeupListener | None = None,
) -> ResultDispatcher:
    return ResultDispatcher(
        factory,
        client,
        settings.agent_runtime_url,
        service_token=settings.internal_service_token,
        policy=ResultDispatchPolicy.from_settings(settings),
        wakeup=wakeup,
    )


def loop_readiness() -> bool:
    supervisor: LoopSupervisor | None = getattr(app.state, "loop_supervisor", None)
    return supervisor is None or supervisor.ready


def artifact_storage_readiness() -> bool:
    """Worker 需要 NFS/Artifact 根目录可挂载；Skill 执行与缓存都依赖它。"""
    return NfsArtifactStore(SharedSettings().artifact_root).root.is_dir()


def wakeup_detail() -> dict[str, str]:
    return {
        "wakeup_hint": getattr(app.state, "wakeup_mode", "uninitialized"),
        "artifact_root": SharedSettings().artifact_root,
    }


app = FastAPI(title="MUAD Agent Worker", version="0.1.0", lifespan=lifespan)
install_api_foundation(app)
install_worker_metrics(app)
install_health_probes(
    app,
    {
        "database": database_readiness(get_engine),
        "artifact_storage": artifact_storage_readiness,
        "worker_loops": loop_readiness,
    },
    detail=wakeup_detail,
)
app.include_router(tasks_router)
app.include_router(runtime_operations_router)
app.include_router(schedules_router)
app.include_router(executions_router)
app.include_router(schedule_drafts_router)
app.include_router(admin_tasks_router)
app.include_router(admin_results_router)
app.include_router(admin_schedules_router)
app.include_router(human_interactions_router)
app.include_router(task_center_router)
