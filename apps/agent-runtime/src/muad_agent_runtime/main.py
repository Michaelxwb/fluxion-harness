import asyncio
import gc
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from fastapi import FastAPI, Request, Response
from muad_agent_core.adjudication.resolver import AdjudicationConfigResolver
from muad_agent_core.adjudication.startup import emit_startup_snapshot
from muad_agent_core.messages import configure_agent_messages
from muad_api import (
    database_readiness,
    install_api_foundation,
    install_health_probes,
    validate_startup,
)
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_common import SharedSettings, process_settings, workspace_policy_from_settings
from muad_common.db_counters import db_stage, db_stage_scope, publish_db_counters
from muad_logging import configure_logging, get_logger
from sqlalchemy import text
from sqlalchemy.pool import AsyncAdaptedQueuePool

from .api.admin_runs import router as admin_runs_router
from .api.artifacts import router as artifacts_router
from .api.learning import router as learning_router
from .api.memory import router as memory_router
from .api.message_deliveries import router as message_deliveries_router
from .api.model_capacity import router as model_capacity_router
from .api.runs import router as runs_router
from .api.tool_operations import router as tool_operations_router
from .api.tool_results import router as tool_results_router
from .api.webchat_history import router as webchat_history_router
from .application.async_tools.continuation_pump import ContinuationPump
from .application.async_tools.control_dispatcher import ControlDispatcher, ControlDispatchPolicy
from .application.async_tools.late_results import LateBackgroundResultPump
from .application.async_tools.local_skill_wait import RecoveryCursor, recover_expired_local_skills
from .application.async_tools.runtime import set_control_dispatcher
from .application.async_tools.supervisor import ExecutionSupervisor, reclaim_stale_executions
from .application.attachments.tool_results import ArtifactResultWriter
from .application.capacity_metrics import capacity_metrics_loop
from .application.channel_retention import retention_policy_from_settings, run_retention_sweep
from .application.continuation_execution import continuation_executor
from .application.executor import ExecutorFactory, default_executor_factory
from .application.leader_election import build_leader_elector
from .application.learning_activation import LearningActivation
from .application.learning_admin_service import LearningAdminService
from .application.learning_case_runner import ProductionCaseRunner, database_credentials_resolver
from .application.learning_jobs import LearningJobRunner
from .application.learning_replay import LearningReplay
from .application.learning_scheduler import LearningSupervisor
from .application.local_skill_supervisor import close_local_skill_supervisor
from .application.memory_consolidation import ConsolidationInvoker
from .application.memory_consolidation_effects import ConsolidationWorker
from .application.memory_supervisor import MemorySupervisor
from .application.message_delivery import TenantMessageDelivery
from .application.message_delivery_pump import (
    DeliveryPumpPolicy,
    GatewayMessageDeliverySender,
    MessageDeliveryPump,
)
from .application.model_control_recovery import ModelControlRecovery
from .application.model_control_sweep import ModelControlSweep
from .application.run_deadline import expire_runs
from .application.run_service import (
    expire_queued_runs,
    reap_abandoned_runs,
    rebuild_run_tick_coordinator,
)
from .application.runtime_wakeup import (
    configure_runtime_wakeup,
    create_runtime_wakeup_hint,
)
from .application.task_artifact_retention import (
    TASK_ARTIFACT_STAGING_GRACE_SEC,
    run_task_artifact_retention,
)
from .application.task_client import WorkerTaskClient
from .infrastructure.cancel_hint import CancelHintStore, create_cancel_hint_store
from .infrastructure.console_client import (
    ConsoleCredentialsClient,
    ConsoleExecutionExportClient,
    ConsoleResolveClient,
)
from .infrastructure.db import dispose_engine, get_engine, get_session_factory
from .infrastructure.gateway_delivery_client import GatewayDeliveryClient
from .infrastructure.http_clients import RuntimeHttpPools, build_runtime_http_pools
from .infrastructure.notification_publisher import close_notification_publisher, start_notification_publisher
from .infrastructure.platform_settings_client import ConsolePlatformSettingsClient
from .infrastructure.runtime_snapshot_store import cleanup_unreferenced_snapshots
from .metrics import (
    DB_PROBE_SECONDS,
    EVENT_LOOP_LAG_SECONDS,
    EXECUTION_SLOT_RECLAIM_METRIC,
    EXECUTION_SLOTS_METRIC,
    GC_COLLECTIONS_TOTAL,
    GC_PAUSE_SECONDS,
    RUNTIME_MAINTENANCE_METRIC,
    SKILL_PRECOMPILE_METRIC,
    install_runtime_metrics,
    record_counter,
    record_gauge,
    record_latency,
    record_outcome,
)

SERVICE_NAME = "muad-agent-runtime"

#: 装配根启动的**独立**循环任务名（各自成任务、退出即停；B-294 的可观测面）。
CONTINUATION_LOOP_NAME = "runtime.continuation"
MEMORY_LOOP_NAME = "runtime.memory"
LEARNING_LOOP_NAME = "runtime.learning"
LEARNING_JOBS_LOOP_NAME = "runtime.learning_jobs"
DEADLINE_LOOP_NAME = "runtime.deadline"
CONTROL_LOOP_NAME = "runtime.control"
REAPER_LOOP_NAME = "runtime.reaper"
EXECUTION_SLOT_LOOP_NAME = "runtime.execution_slots"
DELIVERY_LOOP_NAME = "runtime.delivery"
RETENTION_LOOP_NAME = "runtime.retention"
ORPHAN_OUTPUT_LOOP_NAME = "runtime.orphan_outputs"
CAPACITY_METRICS_LOOP_NAME = "runtime.capacity_metrics"
MODEL_CONTROL_LOOP_NAME = "runtime.model_control"

logger = get_logger(__name__)

configure_logging(SERVICE_NAME)


async def _control_tenants_page(
    session_factory_provider: Any, *, cursor: str, limit: int = 100
) -> tuple[list[str], str]:
    statement = text(
        "SELECT tenant_id FROM ("
        " SELECT tenant_id FROM control.model_definition"
        " UNION SELECT tenant_id FROM control.model_credential"
        " UNION SELECT tenant_id FROM control.model_quota_group"
        ") AS tenants WHERE tenant_id > :cursor ORDER BY tenant_id LIMIT :limit"
    )
    async with session_factory_provider()() as session:
        rows = (await session.scalars(statement, {"cursor": cursor, "limit": limit})).all()
    tenants = [str(item) for item in rows]
    return tenants, tenants[-1] if len(tenants) == limit else ""


async def _run_model_control_tenant(
    recovery: ModelControlRecovery,
    sweep: ModelControlSweep,
    tenant_id: str,
    *,
    owner: str,
) -> bool:
    try:
        if await recovery.needs_recovery(tenant_id):
            recovered = await recovery.recover_tenant(
                tenant_id, force=False, owner=f"{owner}:recovery:{tenant_id}"
            )
            return recovered.failure is not None
        swept = await sweep.sweep_tenant(tenant_id, owner=f"{owner}:sweep:{tenant_id}")
        return swept.failure is not None
    except Exception as exc:  # noqa: BLE001 - tenant failure observable, loop survives
        logger.warning(
            "model_control_tenant_tick_failed",
            extra={"tenant_id": tenant_id, "error_type": type(exc).__name__},
        )
        return True


async def _run_model_control_page(
    session_factory_provider: Any,
    recovery: ModelControlRecovery,
    sweep: ModelControlSweep,
    *,
    cursor: str,
    owner: str,
) -> tuple[str, int]:
    tenants, next_cursor = await _control_tenants_page(
        session_factory_provider, cursor=cursor
    )
    failed = 0
    for tenant_id in tenants:
        failed += int(
            await _run_model_control_tenant(recovery, sweep, tenant_id, owner=owner)
        )
    return next_cursor, failed


async def _model_control_loop(
    session_factory_provider: Any, *, owner: str, interval_sec: float, leader: Any = None
) -> None:
    """Leader-only model-control recovery and bounded SWEEP reconciliation."""
    from .application.leader_election import leader_lease

    recovery = ModelControlRecovery(session_factory_provider)
    sweep = ModelControlSweep(session_factory_provider, recovery=recovery)
    lease = leader_lease(leader, loop_name="runtime.model_control", owner=owner)
    cursor = ""
    try:
        while True:
            await lease.sleep(interval_sec)
            if not await lease.ensure():
                continue
            try:
                cursor, failed = await _run_model_control_page(
                    session_factory_provider,
                    recovery,
                    sweep,
                    cursor=cursor,
                    owner=owner,
                )
                record_outcome(
                    RUNTIME_MAINTENANCE_METRIC,
                    "failed" if failed else "ok",
                    {"loop": "model_control"},
                )
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "model_control"})
                logger.exception("model_control_loop_failed")
    finally:
        await lease.release()

model_control_loop = _model_control_loop


async def _reaper_loop(
    interval_sec: float, *, leader: Any = None, owner: str = "runtime"
) -> None:
    from .application.leader_election import leader_lease

    lease = leader_lease(leader, loop_name="runtime.reaper", owner=owner)
    try:
        while True:
            await lease.sleep(interval_sec)
            if not await lease.ensure():
                continue
            try:
                await reap_abandoned_runs(get_session_factory())
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "reaper"})
                logger.exception("run_reaper_failed")
            else:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "reaper"})
    finally:
        await lease.release()


async def _deadline_loop(
    interval_sec: float, *, leader: Any = None, owner: str = "runtime"
) -> None:
    from .application.leader_election import leader_lease

    cursor = RecoveryCursor()
    lease = leader_lease(leader, loop_name="runtime.deadline", owner=owner)
    try:
        while True:
            if not await lease.ensure():
                await lease.sleep(interval_sec)
                continue
            try:
                await expire_runs(get_session_factory())
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "deadline"})
                logger.exception("run_deadline_sweep_failed")
            try:
                # 初始排队期限到期：与「领取」竞争同一状态 CAS，超时后不再调用模型（§3.2）。
                await expire_queued_runs(get_session_factory())
                # 本地长执行 Sync Skill 租约过期：有结果恢复物化，无结果按未知失败收口。
                await recover_expired_local_skills(get_session_factory(), cursor=cursor)
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "deadline"})
                logger.exception("run_queue_deadline_sweep_failed")
            else:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "deadline"})
            await lease.sleep(interval_sec)
    finally:
        await lease.release()


async def _execution_slot_loop(
    interval_sec: float, supervisor: ExecutionSupervisor, instance_id: str
) -> None:
    """执行槽独立监督循环（与领取/回收/控制各自独立，不排在长任务队尾）。

    按 PG 行事实核验每个在飞槽的 Run 是否仍由本实例持有；失去归属（终态、被 Reaper 或别的
    实例接管、租约已过期）的本地片段即使卡死也被取消并释放槽。归属仍在时不误回收。
    """
    while True:
        await asyncio.sleep(interval_sec)
        try:
            reclaimed = await reclaim_stale_executions(
                get_session_factory(), supervisor, instance_id=instance_id
            )
        except Exception:
            record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "execution_slot"})
            logger.exception("execution_slot_supervision_failed")
            continue
        record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "execution_slot"})
        if reclaimed:
            record_counter(EXECUTION_SLOT_RECLAIM_METRIC, reclaimed)
            logger.warning("execution_slots_reclaimed", extra={"reclaimed": reclaimed})


async def _retention_loop(
    interval_sec: float,
    settings_client: ConsolePlatformSettingsClient,
    *,
    tenant_id: str,
    artifact_root: str,
    leader: Any = None,
    owner: str = "runtime",
) -> None:
    """保留清理的独立 leader-only 维护循环；各批共享同一租户节拍。"""
    from .application.leader_election import leader_lease

    lease = leader_lease(leader, loop_name="runtime.retention", owner=owner)
    try:
        while True:
            await lease.sleep(interval_sec)
            if not await lease.ensure():
                continue
            await _retention_tick(
                settings_client,
                tenant_id=tenant_id,
                artifact_root=artifact_root,
                leader_check=lease.confirm,
            )
    finally:
        await lease.release()


async def _orphan_output_loop(
    artifact_root: str,
    *,
    interval_sec: float,
    leader: Any = None,
    owner: str = "runtime",
) -> None:
    """Low-frequency leader-only bounded cleanup of unreferenced ``outbound/**`` files."""
    from .application.attachments.orphan_outputs import (
        OrphanScanCursor,
        cleanup_orphan_outputs,
    )
    from .application.leader_election import leader_lease

    lease = leader_lease(leader, loop_name=ORPHAN_OUTPUT_LOOP_NAME, owner=owner)
    cursor = OrphanScanCursor()
    try:
        while True:
            await lease.sleep(interval_sec)
            if not await lease.ensure():
                continue
            try:
                report = await cleanup_orphan_outputs(
                    get_session_factory,
                    artifact_root=artifact_root,
                    cursor=cursor,
                )
            except Exception:
                record_outcome(
                    RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "orphan_outputs"}
                )
                logger.exception("orphan_output_cleanup_failed")
            else:
                record_outcome(
                    RUNTIME_MAINTENANCE_METRIC,
                    "failed" if report.database_unavailable else "ok",
                    {"loop": "orphan_outputs"},
                )
    finally:
        cursor.reset()
        await lease.release()


@db_stage_scope("bg:retention")
async def _retention_tick(
    settings_client: ConsolePlatformSettingsClient,
    *,
    tenant_id: str,
    artifact_root: str,
    leader_check: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    try:
        snapshot = await settings_client.fetch_snapshot(tenant_id=tenant_id)
        policy = retention_policy_from_settings(snapshot.settings)
    except Exception:
        record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "retention"})
        logger.exception("webchat_retention_settings_failed")
        return
    try:
        async with get_session_factory()() as session, session.begin():
            report = await run_retention_sweep(
                session,
                policy=policy,
                artifact_root=artifact_root,
                tenant_id=tenant_id,
                leader_check=leader_check,
            )
    except Exception:
        record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "retention"})
        logger.exception("webchat_retention_sweep_failed")
        return
    record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "retention"})
    logger.info("webchat_retention_loop_tick", extra={"summary": report.summary()})
    # 共享快照的无引用超期行复用同一 retention 入口（独立短事务；有引用行由 SQL 排除）。
    if leader_check is None or await leader_check():
        try:
            async with get_session_factory()() as session, session.begin():
                snapshots_removed = await cleanup_unreferenced_snapshots(
                    session,
                    tenant_id=tenant_id,
                    older_than=datetime.now(UTC) - timedelta(days=1),
                )
        except Exception:
            record_outcome(
                RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "snapshot_cleanup"}
            )
            logger.exception("runtime_snapshot_cleanup_failed")
        else:
            if snapshots_removed:
                logger.info(
                    "runtime_snapshot_cleanup_tick",
                    extra={"removed": snapshots_removed},
                )
    # Task 产物的回收由 Runtime owner 做（Worker 不跨 schema 直写）；字节删除在两次短事务
    # 之间，不持行锁，因此与上面的清理分开、各自成败（§3.5.11，TASK-031）。
    if leader_check is not None and not await leader_check():
        return
    try:
        artifacts = await run_task_artifact_retention(
            get_session_factory(),
            artifact_root=artifact_root,
            tenant_id=tenant_id,
            execution_history_days=policy.task_execution_history_days,
        )
    except Exception:
        record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "task_artifacts"})
        logger.exception("task_artifact_retention_failed")
        return
    record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "task_artifacts"})
    if artifacts.removed or artifacts.failed:
        logger.info("task_artifact_retention_tick", extra={"summary": artifacts.summary()})
    # 进程退出留下的 `.staging/` 临时文件按宽限期收敛；进行中的复制 mtime 新，不会被删。
    try:
        staged_removed = await asyncio.to_thread(
            NfsArtifactStore(artifact_root).cleanup_staged,
            older_than_sec=TASK_ARTIFACT_STAGING_GRACE_SEC,
        )
    except Exception:
        record_outcome(
            RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "task_artifact_staging"}
        )
        logger.exception("task_artifact_staging_cleanup_failed")
    else:
        if staged_removed:
            logger.info(
                "task_artifact_staging_cleaned", extra={"removed": staged_removed}
            )


def _mount_delivery_pump(
    settings: SharedSettings,
    platform_settings_client: ConsolePlatformSettingsClient,
    pools: RuntimeHttpPools,
    *,
    wakeup: Any = None,
) -> MessageDeliveryPump:
    """消息级出站投递泵的装配：独立于请求/执行路径（不占执行槽）。

    Run 终态/等待在终态事务里写 `message_delivery`，本泵只重试**已持久**消息，不重新执行
    任何外部写任务；泵由 lifespan 收尾（先停循环再关在飞投递），交付客户端借用装配根的
    业务池（TASK-094：预算唯一来源）。Task 侧 outbox 迁移属 TASK-004。
    """
    client = GatewayDeliveryClient(
        settings.im_gateway_url,
        service_token=settings.internal_service_token,
        timeout_sec=settings.channel_delivery_timeout_sec,
        client=pools.egress,
    )
    return MessageDeliveryPump(
        get_session_factory,
        TenantMessageDelivery(get_session_factory, platform_settings_client),
        GatewayMessageDeliverySender(client),
        DeliveryPumpPolicy.from_settings(settings),
        wakeup=wakeup,
    )


def _build_executor_factory(
    settings: SharedSettings, pools: RuntimeHttpPools, skill_cache: SkillArtifactCache
) -> ExecutorFactory:
    """Run 执行器的装配根工厂：模型/MCP/业务池与任务/交付客户端都注入**同一实例**。

    每个 Run 不再各造一个 httpx 连接池（§3.7「模型/MCP/业务分池」）；「谁造谁收」的规矩仍成立
    ——装配根造、装配根关，Run 片段只借用。业务调用另受 Run 冻结的绝对期限约束（TASK-035）。
    """
    return partial(
        default_executor_factory,
        skill_cache=skill_cache,
        artifact_writer=ArtifactResultWriter(settings.artifact_root),
        model_client=pools.model,
        mcp_client=pools.mcp,
        task_client=WorkerTaskClient(
            settings.agent_worker_url,
            service_token=settings.internal_service_token,
            client=pools.egress,
        ),
        delivery_client=GatewayDeliveryClient(
            settings.im_gateway_url,
            service_token=settings.internal_service_token,
            client=pools.egress,
        ),
        export_client=ConsoleExecutionExportClient(
            settings.console_platform_url,
            service_token=settings.internal_service_token,
            client=pools.egress,
        ),
    )


@dataclass(frozen=True, slots=True)
class _Outbound:
    """装配根拥有的出站资源：分池 + 借用分池的客户端/派发器（谁造谁收）。"""

    pools: RuntimeHttpPools
    cancel_hints: CancelHintStore
    resolve: ConsoleResolveClient
    credentials: ConsoleCredentialsClient
    platform_settings: ConsolePlatformSettingsClient
    dispatcher: ControlDispatcher
    leader: Any = None
    wakeup: Any = None


async def _build_outbound(app: FastAPI, settings: SharedSettings) -> _Outbound:
    """建分池与出站客户端：池在装配根建/关，调用方只借用（design §3.7 唯一来源）。"""
    pools = build_runtime_http_pools(settings)
    cancel_hints = await create_cancel_hint_store(
        settings.redis_url,
        mode=settings.redis_mode,
        seeds=[
            item.strip()
            for item in (settings.redis_cluster_seeds or "").split(",")
            if item.strip()
        ],
    )
    resolve = ConsoleResolveClient(
        settings.console_platform_url,
        service_token=settings.internal_service_token,
        client=pools.control,
    )
    credentials = ConsoleCredentialsClient(
        settings.console_platform_url,
        service_token=settings.internal_service_token,
        client=pools.control,
    )
    platform_settings = ConsolePlatformSettingsClient(
        settings.console_platform_url,
        service_token=settings.internal_service_token,
        client=pools.control,
    )
    wakeup = await create_runtime_wakeup_hint(
        settings.redis_url,
        mode=settings.redis_mode,
        seeds=[
            item.strip()
            for item in (settings.redis_cluster_seeds or "").split(",")
            if item.strip()
        ],
    )
    configure_runtime_wakeup(wakeup)
    app.state.runtime_wakeup = wakeup
    dispatcher = ControlDispatcher(
        get_session_factory(),
        pools.control,
        settings.agent_worker_url,
        service_token=settings.internal_service_token,
        policy=ControlDispatchPolicy.from_settings(settings),
        wakeup=wakeup,
    )
    set_control_dispatcher(dispatcher)
    leader = build_leader_elector(
        settings.redis_url,
        mode=settings.redis_mode,
        seeds=[
            item.strip()
            for item in (settings.redis_cluster_seeds or "").split(",")
            if item.strip()
        ],
    )
    app.state.leader_elector = leader
    app.state.http_pools = pools
    app.state.resolve_client = resolve
    app.state.credentials_client = credentials
    app.state.platform_settings_client = platform_settings
    app.state.control_dispatcher = dispatcher
    app.state.cancel_hint_store = cancel_hints
    return _Outbound(
        pools,
        cancel_hints,
        resolve,
        credentials,
        platform_settings,
        dispatcher,
        leader,
        wakeup,
    )


def _start_loops(app: FastAPI, settings: SharedSettings, outbound: _Outbound) -> list[asyncio.Task[None]]:
    """装配并启动各**独立**循环：续跑/记忆/期限/控制/回收/槽监督/投递/保留清理互不排队尾。

    每个循环是独立的 `asyncio` 任务（具名，退出即停）；执行槽上限与各节拍都来自启动设置
    （§3.7），不在这里复制默认值。
    """
    app.state.skill_cache = SkillArtifactCache(
        NfsArtifactStore(settings.artifact_root),
        settings.skill_cache_root,
        on_precompile_status=lambda status: record_outcome(SKILL_PRECOMPILE_METRIC, status),
    )
    app.state.instance_id = f"{os.getenv('POD_NAME') or socket.gethostname()}:{uuid.uuid4().hex}"
    app.state.execution_supervisor = ExecutionSupervisor(
        max_concurrency=settings.runtime_execution_concurrency
    )
    record_gauge(EXECUTION_SLOTS_METRIC, settings.runtime_execution_concurrency)
    logger.info(
        "execution_slots_configured", extra={"slots": settings.runtime_execution_concurrency}
    )
    app.state.executor_factory = _build_executor_factory(
        settings, outbound.pools, app.state.skill_cache
    )
    resume = continuation_executor(
        outbound.resolve,
        outbound.credentials,
        outbound.platform_settings,
        app.state.execution_supervisor,
        app.state.executor_factory,
        instance_id=app.state.instance_id,
    )
    pump = ContinuationPump(
        get_session_factory(),
        app.state.execution_supervisor,
        resume,
        instance_id=app.state.instance_id,
        lease_sec=settings.run_lease_sec,
        wakeup=outbound.wakeup,
    )
    late_results = LateBackgroundResultPump(
        get_session_factory(),
        poll_sec=settings.async_tool_dispatch_poll_sec,
        wakeup=outbound.wakeup,
    )
    invoker = ConsolidationInvoker(
        get_session_factory(), outbound.credentials, client=outbound.pools.model
    )
    app.state.consolidation_invoker = invoker
    memory = MemorySupervisor(
        ConsolidationWorker(get_session_factory(), invoker),
        instance_id=app.state.instance_id,
        leader=outbound.leader,
        wakeup=outbound.wakeup,
    )
    app.state.memory_supervisor = memory
    factory = get_session_factory()
    replay = LearningReplay(
        factory,
        ProductionCaseRunner(factory, resolve_credentials=database_credentials_resolver(factory)),
    )
    activation = LearningActivation(factory)
    learning = LearningSupervisor(
        factory,
        settings_client=outbound.platform_settings,
        replay=replay,
        activation=activation,
        interval_sec=float(settings.learning_scheduler_interval_sec),
        leader=outbound.leader,
        owner=app.state.instance_id,
    )
    app.state.learning_supervisor = learning
    learning_admin = LearningAdminService(
        factory, activation=activation, settings_client=outbound.platform_settings
    )
    app.state.learning_admin = learning_admin
    learning_jobs = LearningJobRunner(
        factory, replay, settings_provider=learning_admin.learning_settings
    )
    app.state.learning_jobs = learning_jobs
    # 出站投递泵：独立于请求/执行路径（不占执行槽、不受请求并发影响），只重试已持久结果。
    app.state.delivery_pump = _mount_delivery_pump(
        settings,
        outbound.platform_settings,
        outbound.pools,
        wakeup=outbound.wakeup,
    )
    loops = (
        (pump.run_forever(), CONTINUATION_LOOP_NAME),
        (late_results.run_forever(), "runtime.late_results"),
        (memory.run_forever(), MEMORY_LOOP_NAME),
        (learning.run_forever(), LEARNING_LOOP_NAME),
        (learning_jobs.run_forever(), LEARNING_JOBS_LOOP_NAME),
        (
            _deadline_loop(
                settings.run_reaper_interval_sec,
                leader=outbound.leader,
                owner=app.state.instance_id,
            ),
            DEADLINE_LOOP_NAME,
        ),
        (outbound.dispatcher.run_forever(), CONTROL_LOOP_NAME),
        (
            _reaper_loop(
                settings.run_reaper_interval_sec,
                leader=outbound.leader,
                owner=app.state.instance_id,
            ),
            REAPER_LOOP_NAME,
        ),
        # 槽位独立监督循环：与领取/回收/控制各自独立，长任务不阻塞它，它也不阻塞长任务。
        (
            _execution_slot_loop(
                settings.run_reaper_interval_sec,
                app.state.execution_supervisor,
                app.state.instance_id,
            ),
            EXECUTION_SLOT_LOOP_NAME,
        ),
        (app.state.delivery_pump.run_forever(), DELIVERY_LOOP_NAME),
        # 队列/等待年龄/内存队列：HPA 的自定义指标来源；采样失败不杀死循环。
        (
            capacity_metrics_loop(
                get_session_factory(),
                tenant_id=settings.default_tenant_id,
                interval_sec=max(2.0, float(settings.run_reaper_interval_sec)),
            ),
            CAPACITY_METRICS_LOOP_NAME,
        ),
        # 保留清理：节拍沿用既有维护节拍（§3.7「不新增同义键」），一处来源。
        (
            _retention_loop(
                settings.run_reaper_interval_sec,
                outbound.platform_settings,
                tenant_id=settings.default_tenant_id,
                artifact_root=settings.artifact_root,
                leader=outbound.leader,
                owner=app.state.instance_id,
            ),
            RETENTION_LOOP_NAME,
        ),
        (
            _model_control_loop(
                get_session_factory,
                owner=app.state.instance_id,
                interval_sec=max(1.0, float(settings.run_reaper_interval_sec)),
                leader=outbound.leader,
            ),
            MODEL_CONTROL_LOOP_NAME,
        ),
        (
            _orphan_output_loop(
                settings.artifact_root,
                interval_sec=max(60.0, float(settings.run_reaper_interval_sec) * 60.0),
                leader=outbound.leader,
                owner=app.state.instance_id,
            ),
            ORPHAN_OUTPUT_LOOP_NAME,
        ),
    )
    tasks = [
        asyncio.create_task(cast(Coroutine[Any, Any, None], loop), name=name)
        for loop, name in loops
    ]
    tasks.append(asyncio.create_task(_sample_db_pool(), name="runtime.db_pool"))
    probe_ms = int(os.environ.get("DB_PROBE_INTERVAL_MS", "0") or "0")
    if probe_ms > 0:
        tasks.append(
            asyncio.create_task(
                _db_probe_loop(max(0.01, probe_ms / 1000.0)), name="runtime.db_probe"
            )
        )
    lag_ms = int(os.environ.get("LOOP_LAG_INTERVAL_MS", "0") or "0")
    if lag_ms > 0:
        tasks.append(
            asyncio.create_task(
                _loop_lag_loop(max(0.002, lag_ms / 1000.0)), name="runtime.loop_lag"
            )
        )
    if os.environ.get("GC_PROBE") == "1":
        gc.callbacks.append(_gc_probe_callback())
        tasks.append(asyncio.create_task(_gc_flush_loop(0.1), name="runtime.gc_probe"))
    named = {task.get_name(): task for task in tasks}
    # 既有观测点保持原名（TASK-032/066 的验收与运维都读它们）。
    app.state.execution_slot_task = named[EXECUTION_SLOT_LOOP_NAME]
    app.state.delivery_pump_task = named[DELIVERY_LOOP_NAME]
    app.state.retention_task = named[RETENTION_LOOP_NAME]
    app.state.model_control_task = named[MODEL_CONTROL_LOOP_NAME]
    app.state.orphan_output_task = named[ORPHAN_OUTPUT_LOOP_NAME]
    return tasks


async def _measure_loop_lag(interval_sec: float) -> float:
    """一个固定间隔 sleep 的实际超时：差值就是事件循环被占住的时间。"""
    deadline = time.monotonic() + interval_sec
    await asyncio.sleep(interval_sec)
    return max(0.0, time.monotonic() - deadline)


async def _loop_lag_loop(interval_sec: float) -> None:
    """持续采样事件循环 lag（诊断，默认关闭；只读、不改业务语义）。"""
    while True:
        record_latency(EVENT_LOOP_LAG_SECONDS, await _measure_loop_lag(interval_sec))


#: GC 回调运行在 stop-the-world 窗口内，只能做无锁、无容器分配的写入。
#: `record_*` 会取 metrics 注册表锁；锁若被 GC 挂起的线程持有，回调会把整个进程锁死
#: （2026-10-28 实测 4/8 runtime 卡死）。因此回调只写定长环形缓冲，
#: 由事件循环里的 `_gc_flush_loop` 转成指标。
_GC_RING_SIZE = 256
_GC_RING: list[float] = [0.0] * _GC_RING_SIZE
_GC_RING_WRITE: list[int] = [0]
_GC_STARTED: list[float] = [0.0, 0.0, 0.0]
_GC_TOTALS: list[int] = [0, 0, 0]


def _gc_probe_callback() -> Callable[[str, dict[str, int]], None]:
    """GC 停顿探针：只写环形缓冲；不取锁、不记指标、不做容器分配。"""

    def on_gc(phase: str, info: dict[str, int]) -> None:
        generation = int(info.get("generation", -1))
        if not 0 <= generation < len(_GC_STARTED):
            return
        if phase == "start":
            _GC_STARTED[generation] = time.monotonic()
            return
        begin = _GC_STARTED[generation]
        if begin <= 0.0:
            return
        _GC_STARTED[generation] = 0.0
        index = _GC_RING_WRITE[0] % _GC_RING_SIZE
        _GC_RING[index] = time.monotonic() - begin
        _GC_RING_WRITE[0] += 1
        _GC_TOTALS[generation] += 1

    return on_gc


async def _gc_flush_loop(interval_sec: float) -> None:
    """把 GC 回调的无锁环形缓冲转成指标；回调内不取注册表锁。"""
    flushed = [0, 0, 0]
    read_index = 0
    while True:
        await asyncio.sleep(interval_sec)
        write_index = _GC_RING_WRITE[0]
        # 只保留最近一个环的样本；更早的已被覆盖，不能重复计数。
        for total_index in range(max(read_index, write_index - _GC_RING_SIZE), write_index):
            record_latency(GC_PAUSE_SECONDS, _GC_RING[total_index % _GC_RING_SIZE])
        read_index = write_index
        for generation in range(len(_GC_TOTALS)):
            delta = _GC_TOTALS[generation] - flushed[generation]
            if delta > 0:
                record_counter(
                    GC_COLLECTIONS_TOTAL, float(delta), {"generation": str(generation)}
                )
                flushed[generation] = _GC_TOTALS[generation]


async def _db_probe_loop(interval_sec: float) -> None:
    """每进程 SELECT 1 探针：池/连接/await 的纯往返成本（诊断，默认关闭）。

    用应用自己的 session factory/池；只读、自动回滚；失败不杀循环，只留警告与样本。
    """
    factory = get_session_factory()
    while True:
        started = time.monotonic()
        try:
            async with factory() as session:
                await session.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001 —— 诊断循环不能因一次失败退出
            logger.warning("db_probe_failed", exc_info=True)
        finally:
            record_latency(DB_PROBE_SECONDS, time.monotonic() - started)
        await asyncio.sleep(interval_sec)


async def _sample_db_pool() -> None:
    """每 2s 发布连接池占用：池耗尽+阻塞式取连接会同时拖死准入与执行，必须可观测。"""
    while True:
        # AsyncEngine.pool 的静态类型是基类 Pool，运行时是 QueuePool 适配器（取数只在后者上有）。
        pool = cast(AsyncAdaptedQueuePool, get_engine().pool)
        record_gauge("db_pool_checked_out", pool.checkedout())
        record_gauge("db_pool_size", pool.size())
        publish_db_counters(record_gauge)
        await asyncio.sleep(2.0)


async def _stop_loops(tasks: list[asyncio.Task[None]]) -> None:
    """退出即停：取消全部独立循环并等待收尾（只吞取消，不吞真实错误）。"""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await task


async def _close_resources(app: FastAPI, outbound: _Outbound) -> None:
    """收尾：先停泵/槽监督，再关装配根拥有的资源；分池最后关（借用方先停）。"""
    errors: list[Exception] = []

    async def attempt(label: str, operation: Any) -> None:
        try:
            await operation()
        except Exception as exc:
            logger.warning(
                "shutdown_resource_close_failed",
                extra={"resource": label, "error_type": type(exc).__name__},
            )
            errors.append(exc)

    configure_runtime_wakeup(None)
    if outbound.leader is not None:
        await attempt("leader", outbound.leader.aclose)
    if outbound.wakeup is not None:
        await attempt("wakeup", outbound.wakeup.aclose)
    await attempt("memory_supervisor", app.state.memory_supervisor.close)
    await attempt("learning_supervisor", app.state.learning_supervisor.close)
    await attempt("delivery_pump", app.state.delivery_pump.close)
    await attempt("execution_supervisor", app.state.execution_supervisor.close)
    await attempt("notifications", close_notification_publisher)
    await attempt("local_skill_supervisor", close_local_skill_supervisor)
    await attempt("run_tick_coordinator", rebuild_run_tick_coordinator)
    set_control_dispatcher(None)
    await attempt("cancel_hints", outbound.cancel_hints.aclose)
    # 退出后不留已切断的分池给请求路径：HTTP 依赖回落到按需自建的客户端（deps 的既有兜底）。
    app.state.executor_factory = None
    await attempt("pools", outbound.pools.aclose)
    if errors:
        raise errors[0]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = process_settings()
    # 启动快照：内部服务门控等热路径只读这一份，不逐请求重读 env/.env。
    app.state.settings = settings
    app.state.workspace_policy = workspace_policy_from_settings(settings)
    configure_agent_messages(settings.agent_messages_file)
    # 启动期校验审核配置：非法域档位/取值立即失败，而不是等到第一个 Run。
    # 校验通过后再打一条启动快照（F19/RULE-D9）：宽松档结构化日志 + 告警指标留痕。
    emit_startup_snapshot(AdjudicationConfigResolver.resolve(), source="env")
    artifact_store = NfsArtifactStore(settings.artifact_root)
    await validate_startup(
        settings,
        get_engine(),
        artifact_store,
        migrations_dir=settings.migrations_dir,
    )
    outbound = await _build_outbound(app, settings)
    start_notification_publisher()
    tasks = _start_loops(app, settings, outbound)
    try:
        yield
    finally:
        await _stop_loops(tasks)
        from .application.event_batcher import close_event_batcher

        try:
            await close_event_batcher()
            await _close_resources(app, outbound)
        finally:
            await dispose_engine()
            # 测试/同进程重入不继承上一轮启动快照；生产退出后进程即结束。
            app.state.settings = None


app = FastAPI(title="MUAD Agent Runtime", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def _db_stage_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    path = request.url.path
    if "notifications" in path:
        stage = "poll"
    elif path.startswith("/api/v1/webchat"):
        stage = "webchat"
    elif path.startswith("/internal"):
        stage = "internal"
    else:
        stage = "api"
    with db_stage(stage):
        return await call_next(request)
install_api_foundation(app)
install_runtime_metrics(app)
install_health_probes(
    app,
    {
        "database": database_readiness(get_engine),
        "artifact_storage": lambda: NfsArtifactStore(SharedSettings().artifact_root).root.is_dir(),
    },
)
app.include_router(runs_router)
app.include_router(admin_runs_router)
app.include_router(artifacts_router)
app.include_router(memory_router)
app.include_router(learning_router)
app.include_router(tool_results_router)
app.include_router(tool_operations_router)
app.include_router(model_capacity_router)
app.include_router(webchat_history_router)
app.include_router(message_deliveries_router)
