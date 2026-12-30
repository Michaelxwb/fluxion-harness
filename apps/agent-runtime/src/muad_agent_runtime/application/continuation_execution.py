"""Rebuild from a frozen snapshot and canonical facts; only credentials are refreshed."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

from muad_contracts import ResolvedAgent, ResolvedMcpServer, ResolvedModel, ResolvedSkill
from muad_contracts.platform_settings import PlatformSettingsClient
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import get_session_factory
from ..infrastructure.model_config_reader import MemberRef
from ..infrastructure.models.runtime import RunRecord
from .async_tools.continuation_service import (
    ExecutionLeaseLost,
    ExecutionLifecycle,
    bind_execution_lifecycle,
    reset_execution_lifecycle,
)
from .async_tools.supervisor import ExecutionSupervisor
from .attachments.inbound import PersistedAttachment, attachments_from_payload
from .context_settings import PoolExecutionPolicy, compaction_settings_of, pool_execution_policy_of
from .executor import ExecutorEvent, ExecutorFactory
from .ports import CredentialsClient, ResolveClient
from .run_service import (
    RunService,
    _parallel_reads,
    adjudication_settings_of,
    execution_defaults_of,
    frozen_model_members_of,
    frozen_summary_members_of,
    read_segment_start,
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
    pool: PoolExecutionPolicy | None
    summary_members: tuple[MemberRef, ...] | None
    current_text: str
    current_attachments: tuple[PersistedAttachment, ...]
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
        submission_id, start_event, payload = await read_segment_start(session, run)
        await _restore_and_run(
            service,
            run,
            submission_id,
            start_event=start_event,
            input_payload=payload,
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
    start_event: ExecutorEvent | None,
    input_payload: Mapping[str, object] | None,
    heartbeat_task: asyncio.Task[None] | None = None,
    lifecycle: ExecutionLifecycle | None = None,
) -> None:
    inputs = await _prepare_continuation(service, run, input_payload)
    stream = service._stream_run(
        run=run,
        agent=inputs.agent,
        model=inputs.model,
        skills=inputs.skills,
        mcp_servers=inputs.mcp_servers,
        mcp_secrets=inputs.mcp_secrets,
        submission_id=submission_id,
        resumed=True,
        start_event=start_event,
        policy_json=inputs.policy,
        compaction=compaction_settings_of(inputs.policy),
        execution=execution_defaults_of(inputs.policy),
        summary_model=inputs.summary,
        current_text=inputs.current_text,
        current_attachments=inputs.current_attachments,
        pool=inputs.pool,
        members=frozen_model_members_of(inputs.policy),
        summary_members=inputs.summary_members,
        # 续跑段沿用 Run 快照里的审核档位（不回溯），不在这里回退 from_env。
        adjudication=adjudication_settings_of(inputs.policy),
        heartbeat_task=heartbeat_task,
        lifecycle=lifecycle,
    )
    async for _ in stream:
        pass


async def _prepare_continuation(
    service: RunService, run: RunRecord, input_payload: Mapping[str, object] | None,
) -> _ContinuationInputs:
    snapshot = await service._load_snapshot(run)
    # 快照已读进内存；后续是凭据网络调用 + 整段模型流。连接必须先归还池，
    # 否则 continuation 执行期间会留下 idle-in-tx（100 用户实测 40 条）。
    service.detach(snapshot)
    await service.release_session()
    agent, model, skills, servers = service._frozen_definitions(snapshot)
    pool = pool_execution_policy_of(snapshot.policy_json)
    summary = summary_model_of(snapshot.policy_json)
    summary_members = frozen_summary_members_of(snapshot.policy_json)
    # 自动续跑总会装配 Run 上下文。池化摘要只在预占后按选中成员取钥匙，
    # 空成员也由分配器明确拒绝。直连摘要仍在这里取凭据并处理缺失。
    defer_summary = (
        summary is not None
        and summary.id != model.id
        and pool is not None
        and summary_members is not None
        and run.lease_owner is not None
        and run.deadline_at is not None
        and service._credentials_client is not None
    )
    (model, resolved_summary, secrets), (text, attachments) = await _parallel_reads(
        service._runtime_credentials(
            run.id, run.tenant_id, run.user_id, model, servers,
            summary_model=None if defer_summary else summary,
        ),
        _current_input(service, run, input_payload),
    )
    return _ContinuationInputs(
        agent=agent,
        model=model,
        skills=skills,
        mcp_servers=servers,
        mcp_secrets=secrets,
        summary=summary if defer_summary else resolved_summary,
        pool=pool,
        summary_members=summary_members,
        current_text=text,
        current_attachments=attachments,
        policy=snapshot.policy_json,
    )


async def _current_input(
    service: RunService, run: RunRecord, payload: Mapping[str, object] | None,
) -> tuple[str, tuple[PersistedAttachment, ...]]:
    if payload is None:
        return "", ()
    ids = [item.artifact_id for item in attachments_from_payload(payload.get("attachments"))]
    live = await service._load_inbound_attachments(run, ids) if ids else ()
    # An IN query has no message order. Only return verified, still-live references.
    by_id = {item.artifact_id: item for item in live}
    attachments = tuple(by_id[key] for key in ids if key in by_id)
    text = str(payload.get("text", ""))
    missing = [str(i) for i, key in enumerate(ids, 1) if key not in by_id]
    if missing:
        text += f"\n[本条消息第 {'、'.join(missing)} 个附件不可用，请勿用其他附件替代。]"
    return text, attachments
