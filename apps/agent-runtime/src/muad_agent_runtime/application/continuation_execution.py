"""Rebuild from a frozen snapshot and canonical facts; only credentials are refreshed."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial
from uuid import UUID

from muad_contracts import ResolvedAgent, ResolvedMcpServer, ResolvedModel, ResolvedSkill
from muad_logging import get_logger
from sqlalchemy import func, select

from ..infrastructure.db import get_session_factory
from ..infrastructure.models.runtime import CanonicalEvent, RunRecord, RunSubmission
from .async_tools.continuation_service import (
    ExecutionLeaseLost,
    ExecutionLifecycle,
    bind_execution_lifecycle,
    reset_execution_lifecycle,
)
from .async_tools.supervisor import ExecutionSupervisor
from .attachments.inbound import PersistedAttachment, attachments_from_payload
from .context_settings import compaction_settings_of, pool_execution_policy_of
from .executor import ExecutorFactory
from .ports import CredentialsClient, PlatformSettingsClient, ResolveClient
from .run_service import (
    RunService,
    execution_defaults_of,
    frozen_model_members_of,
    frozen_summary_members_of,
    summary_model_of,
)

logger = get_logger(__name__)


def continuation_executor(
    resolve: ResolveClient,
    credentials: CredentialsClient,
    settings: PlatformSettingsClient,
    supervisor: ExecutionSupervisor,
    factory: ExecutorFactory,
    *,
    instance_id: str,
) -> Callable[[RunRecord], Awaitable[None]]:
    return partial(_execute, resolve, credentials, settings, supervisor, factory, instance_id)


async def _execute(
    resolve: ResolveClient,
    credentials: CredentialsClient,
    settings: PlatformSettingsClient,
    supervisor: ExecutionSupervisor,
    executor: ExecutorFactory,
    instance: str,
    run: RunRecord,
) -> None:
    from muad_api.context import TRACE_CORRELATION_FIELDS, context_scope

    fields = {name: "" for name in TRACE_CORRELATION_FIELDS}
    fields.update(
        trace_id=run.trace_id,
        run_id=str(run.id),
        conversation_id=str(run.conversation_id),
        platform_user_id=str(run.user_id),
        agent_id=str(run.agent_id),
        snapshot_id=str(run.snapshot_id),
    )
    with context_scope(tenant_id=run.tenant_id, caller_service="agent-runtime", **fields):
        async with get_session_factory()() as session:
            service = RunService(
                session,
                resolve,
                instance,
                settings,
                executor_factory=executor,
                credentials_client=credentials,
                supervisor=supervisor,
            )
            lifecycle = ExecutionLifecycle()
            token = bind_execution_lifecycle(lifecycle)
            heartbeat = asyncio.create_task(
                service._renew_lease_loop(
                    run,
                    lifecycle=lifecycle,
                    execution_task=asyncio.current_task(),
                )
            )
            submission_id: UUID | None = None
            try:
                submission = (
                    await session.scalars(
                        select(RunSubmission)
                        .where(
                            RunSubmission.run_id == run.id,
                            RunSubmission.tenant_id == run.tenant_id,
                            RunSubmission.is_deleted.is_(False),
                        )
                        .order_by(RunSubmission.create_time.desc(), RunSubmission.id)
                        .limit(1)
                    )
                ).one()
                submission_id = submission.id
                await _restore_and_run(
                    service,
                    run,
                    submission_id,
                    heartbeat_task=heartbeat,
                    lifecycle=lifecycle,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if (
                    submission_id is None
                    or lifecycle.stop_reason is not None
                    or lifecycle.terminal_intent
                    or isinstance(exc, ExecutionLeaseLost)
                ):
                    logger.warning(
                        "continuation_failed_without_terminal_settlement",
                        extra={
                            "run_id": str(run.id),
                            "error_type": type(exc).__name__,
                            "terminal_intent": lifecycle.terminal_intent,
                            "stop_reason": (
                                str(lifecycle.stop_reason) if lifecycle.stop_reason else None
                            ),
                        },
                    )
                    raise
                await service._finalize_failed(
                    run, submission_id, exc, agent_key="continuation"
                )
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
                reset_execution_lifecycle(token)


async def _restore_and_run(
    service: RunService,
    run: RunRecord,
    submission_id: UUID,
    *,
    heartbeat_task: asyncio.Task[None] | None = None,
    lifecycle: ExecutionLifecycle | None = None,
) -> None:
    snapshot = await service._load_snapshot(run)
    # 快照已读进内存；后续是凭据网络调用 + 整段模型流。连接必须先归还池，
    # 否则 continuation 执行期间会留下 idle-in-tx（100 用户实测 40 条）。
    # 快照要先移出 Session：close() 会让留在 Session 里的 ORM 行过期。
    service.detach(snapshot)
    await service.release_session()
    agent = ResolvedAgent.model_validate(snapshot.agent_json)
    model = ResolvedModel.model_validate(snapshot.model_json)
    skills = tuple(ResolvedSkill.model_validate(item) for item in snapshot.skill_catalog_json)
    servers = tuple(ResolvedMcpServer.model_validate(item) for item in snapshot.mcp_catalog_json)
    model, summary, secrets = await service._runtime_credentials(
        run.id,
        run.tenant_id,
        run.user_id,
        model,
        servers,
        summary_model=summary_model_of(snapshot.policy_json),
    )
    text, attachments = await _current_input(service, run, submission_id)
    # 续跑的 `resumed` 只取受理时持久化的 RUN_CREATED；`execution_epoch > 1` 不是授权事实，
    # 也不能替它发言。事件缺失时授权侧 fail closed（见 `draft_authorization`）；这里仅保留
    # 展示用的“这是一段续跑”默认值。
    persisted_resumed = await _persisted_resumed(run, submission_id)
    # 队列领取（continuation pump）执行的 Run 也是**同一个 Run 的冻结快照**：模型池策略与
    # 非密钥成员引用必须一并带进 executor。漏传会让这条路径静默退回直连 provider——
    # 不预占容量、不计调度、没有租约（双实例下偶发“某次调用凭空少一条 dispatch/lease”）。
    stream = service._stream_run(
        run=run,
        agent=agent,
        model=model,
        skills=skills,
        mcp_servers=servers,
        mcp_secrets=secrets,
        history=(),
        submission_id=submission_id,
        resumed=True if persisted_resumed is None else persisted_resumed,
        compaction=compaction_settings_of(snapshot.policy_json),
        execution=execution_defaults_of(snapshot.policy_json),
        summary_model=summary,
        current_text=text,
        current_attachments=attachments,
        pool=pool_execution_policy_of(snapshot.policy_json),
        members=frozen_model_members_of(snapshot.policy_json),
        summary_members=frozen_summary_members_of(snapshot.policy_json),
        heartbeat_task=heartbeat_task,
        lifecycle=lifecycle,
    )
    async for _ in stream:
        pass


async def _persisted_resumed(run: RunRecord, submission_id: UUID) -> bool | None:
    """受理时写入的段起点事实；缺失或形状不对都返回 None，不猜。"""
    async with get_session_factory()() as session:
        payload = await session.scalar(
            select(CanonicalEvent.payload_json)
            .where(
                CanonicalEvent.tenant_id == run.tenant_id,
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.submission_id == submission_id,
                CanonicalEvent.event_type == "RUN_CREATED",
                CanonicalEvent.is_deleted.is_(False),
            )
            .order_by(CanonicalEvent.seq)
            .limit(1)
        )
    value = payload.get("resumed") if isinstance(payload, dict) else None
    return value if isinstance(value, bool) else None


async def _current_input(
    service: RunService, run: RunRecord, submission_id: UUID
) -> tuple[str, tuple[PersistedAttachment, ...]]:
    async with get_session_factory()() as session:
        user = await session.scalar(select(CanonicalEvent).where(
            CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
            CanonicalEvent.submission_id == submission_id, CanonicalEvent.event_type == "USER_MESSAGE",
            CanonicalEvent.is_deleted.is_(False)).order_by(CanonicalEvent.seq.desc()).limit(1))
        waiting = await session.scalar(select(func.max(CanonicalEvent.seq)).where(
            CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
            CanonicalEvent.event_type == "RUN_WAITING_TOOL", CanonicalEvent.is_deleted.is_(False)))
    if user is None or user.seq <= (waiting or 0):
        return "", ()
    ids = {item.artifact_id for item in attachments_from_payload(user.payload_json.get("attachments"))}
    attachments = await service._load_inbound_attachments(run) if ids else ()
    selected = tuple(item for item in attachments if item.artifact_id in ids)
    return str(user.payload_json.get("text", "")), selected
