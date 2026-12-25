"""Rebuild from a frozen snapshot and canonical facts; only credentials are refreshed."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

from muad_contracts import ResolvedAgent, ResolvedMcpServer, ResolvedModel, ResolvedSkill
from muad_logging import get_logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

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
    adjudication_settings_of,
    execution_defaults_of,
    frozen_model_members_of,
    frozen_summary_members_of,
    summary_model_of,
)

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class _ContinuationInputs:
    agent: ResolvedAgent
    model: ResolvedModel
    skills: tuple[ResolvedSkill, ...]
    mcp_servers: tuple[ResolvedMcpServer, ...]
    mcp_secrets: dict[str, str]
    summary: ResolvedModel | None
    current_text: str
    current_attachments: tuple[PersistedAttachment, ...]
    resumed: bool
    policy: Mapping[str, Any]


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
            await _execute_service(service, session, run)


async def _execute_service(
    service: RunService, session: AsyncSession, run: RunRecord
) -> None:
    lifecycle = ExecutionLifecycle()
    token = bind_execution_lifecycle(lifecycle)
    execution_task = asyncio.current_task()

    async def _heartbeat_loop() -> None:
        await service._renew_lease_loop(
            run,
            lifecycle=lifecycle,
            execution_task=execution_task,
        )

    heartbeat: asyncio.Task[None] = asyncio.create_task(_heartbeat_loop())
    submission_id: UUID | None = None
    try:
        submission_id = await _submission_id(session, run)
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
        await _handle_continuation_failure(
            service, run, submission_id, exc, lifecycle
        )
    finally:
        try:
            await lifecycle.stop_heartbeat(heartbeat)
        finally:
            reset_execution_lifecycle(token)


async def _submission_id(session: AsyncSession, run: RunRecord) -> UUID:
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
    return submission.id


async def _handle_continuation_failure(
    service: RunService,
    run: RunRecord,
    submission_id: UUID | None,
    exc: Exception,
    lifecycle: ExecutionLifecycle,
) -> None:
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
        raise exc
    await service._finalize_failed(run, submission_id, exc, agent_key="continuation")


async def _restore_and_run(
    service: RunService,
    run: RunRecord,
    submission_id: UUID,
    *,
    heartbeat_task: asyncio.Task[None] | None = None,
    lifecycle: ExecutionLifecycle | None = None,
) -> None:
    inputs = await _prepare_continuation(service, run, submission_id)
    stream = service._stream_run(
        run=run,
        agent=inputs.agent,
        model=inputs.model,
        skills=inputs.skills,
        mcp_servers=inputs.mcp_servers,
        mcp_secrets=inputs.mcp_secrets,
        history=(),
        submission_id=submission_id,
        resumed=inputs.resumed,
        compaction=compaction_settings_of(inputs.policy),
        execution=execution_defaults_of(inputs.policy),
        summary_model=inputs.summary,
        current_text=inputs.current_text,
        current_attachments=inputs.current_attachments,
        pool=pool_execution_policy_of(inputs.policy),
        members=frozen_model_members_of(inputs.policy),
        summary_members=frozen_summary_members_of(inputs.policy),
        # 续跑段沿用 Run 快照里的审核档位（不回溯），不在这里回退 from_env。
        adjudication=adjudication_settings_of(inputs.policy),
        heartbeat_task=heartbeat_task,
        lifecycle=lifecycle,
    )
    async for _ in stream:
        pass


async def _prepare_continuation(
    service: RunService, run: RunRecord, submission_id: UUID
) -> _ContinuationInputs:
    snapshot = await service._load_snapshot(run)
    # 快照已读进内存；后续是凭据网络调用 + 整段模型流。连接必须先归还池，
    # 否则 continuation 执行期间会留下 idle-in-tx（100 用户实测 40 条）。
    service.detach(snapshot)
    await service.release_session()
    agent = ResolvedAgent.model_validate(snapshot.agent_json)
    model = ResolvedModel.model_validate(snapshot.model_json)
    skills = tuple(
        ResolvedSkill.model_validate(item) for item in snapshot.skill_catalog_json
    )
    servers = tuple(
        ResolvedMcpServer.model_validate(item) for item in snapshot.mcp_catalog_json
    )
    model, summary, secrets = await service._runtime_credentials(
        run.id,
        run.tenant_id,
        run.user_id,
        model,
        servers,
        summary_model=summary_model_of(snapshot.policy_json),
    )
    text, attachments = await _current_input(service, run, submission_id)
    persisted_resumed = await _persisted_resumed(run, submission_id)
    return _ContinuationInputs(
        agent=agent,
        model=model,
        skills=skills,
        mcp_servers=servers,
        mcp_secrets=secrets,
        summary=summary,
        current_text=text,
        current_attachments=attachments,
        resumed=True if persisted_resumed is None else persisted_resumed,
        policy=snapshot.policy_json,
    )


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
