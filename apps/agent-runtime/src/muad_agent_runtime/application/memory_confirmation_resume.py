"""Consume a real user confirmation with the caller's canonical/Run transaction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import process_settings
from muad_contracts import is_web_surface_channel, web_surface_channels_from_settings
from muad_contracts.memory import (
    MemoryConfirmationInput,
    MemoryConfirmationProposal,
    memory_hash,
)
from muad_contracts.platform_settings import MemoryPolicySettings
from muad_contracts.tasks import ContractModel
from muad_contracts.webchat import WebchatConfirmation, WebchatConfirmationOption
from muad_logging import get_logger
from pydantic import AwareDatetime, StrictBool, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import CanonicalEvent, MemoryScope, RunInterrupt, RunRecord, UserMemory
from .memory_commands import MemoryWriteContext
from .memory_identity import memory_key as build_memory_key
from .memory_observability import after_commit, observe
from .memory_proposals import (
    CONFIRM_VERB,
    REJECT_VERB,
    confirmation_source,
)
from .memory_service import MemoryService
from .run_events import EventWriter

logger = get_logger(__name__)
#: 用户确认/拒绝的动词：文本解析（`_ANSWER`）与 API-15 的选项值（`confirmation_selection`）
#: 共用 `memory_proposals` 的那一份——投影出来的选项就是 resume 能消费的文本，两处各拼一份就会漂移。
_ANSWER = re.compile(
    rf"({CONFIRM_VERB}|{REJECT_VERB})\s+"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[。.!！]?",
    re.I,
)
#: 文本渠道的短回答：只回复动词（可带句末标点）。仅当 Run 恰有一个待确认候选时消费。
_SHORT_ANSWER = re.compile(rf"({CONFIRM_VERB}|{REJECT_VERB})[。.!！]?", re.I)


@dataclass(frozen=True, slots=True)
class ConfirmationBinding:
    """网页 resume 携带的原提议身份（API-08 `submission_id` + `source_event_id` 两个判别键）。

    两个都要：半个绑定不是请求语义（`ResumeRunRequest` 在校验层拒绝），应用层因此不用处理
    「只有一半」的中间态。
    """

    submission_id: UUID
    source_event_id: UUID


@dataclass(frozen=True, slots=True)
class PendingConfirmation:
    interrupt: RunInterrupt
    answer: MemoryConfirmationInput


def confirmation_selection(action: Literal["CONFIRM", "REJECT"], proposal_id: UUID) -> str:
    """选项值 = resume 能消费的文本：动词与编号格式与 `_ANSWER` 同源（不另拼一份）。"""
    return f"{CONFIRM_VERB if action == 'CONFIRM' else REJECT_VERB} {proposal_id}"


def confirmation_view(
    proposal: MemoryConfirmationProposal, proposal_id: UUID, prompt: str, expires_at: datetime
) -> WebchatConfirmation:
    return WebchatConfirmation(
        submission_id=proposal.submission_id,
        source_event_id=proposal.evidence.source_event_id,
        kind="MEMORY",
        prompt=_webchat_prompt(prompt, proposal_id),
        options=[
            WebchatConfirmationOption(
                value=confirmation_selection("CONFIRM", proposal_id), label=CONFIRM_VERB
            ),
            WebchatConfirmationOption(value=confirmation_selection("REJECT", proposal_id), label=REJECT_VERB),
        ],
        expires_at=expires_at,
    )


def _webchat_prompt(prompt: str, proposal_id: UUID) -> str:
    """WebChat 卡片已有独立期限与按钮：去掉文本渠道的期限行与回复指令。

    用 rsplit 取**最后一个** `有效至：`：候选内容本身若包含同样文本，不会被误当成期限行。
    兼容旧事件的 `\\n有效至：` 与新的 `\\n\\n有效至：` 两种排版。
    """
    for marker in ("\n\n有效至：", "\n有效至："):
        if marker in prompt:
            return prompt.rsplit(marker, 1)[0].rstrip()
    return (
        prompt.removesuffix(f"\n请回复“{CONFIRM_VERB}”或“{REJECT_VERB}”。")
        .removesuffix(
            f"\n请回复“{CONFIRM_VERB} {proposal_id}”或“{REJECT_VERB} {proposal_id}”。"
        )
        .rstrip()
    )


class ConfirmationResult(ContractModel):
    outcome: Literal["CONFIRMED", "REJECTED", "STALE"]
    saved: StrictBool = False
    memory_key: str | None = None
    version: int | None = None
    expires_at: AwareDatetime | None = None


def prepare_confirmation(
    interrupts: list[RunInterrupt],
    text: str,
    *,
    confirmation: ConfirmationBinding | None = None,
    now: datetime | None = None,
) -> PendingConfirmation | None:
    """`interrupts` 是该 Run 的全部中断：终态提议的确认必须被拒，不得静默降级为普通消息。

    `confirmation` 是网页 resume 的原提议身份（API-08）：给出时必须与**锁内读到的**原提议逐项
    一致 —— 别的 submission/source 的确认不能消费本 Run 的待确认（RISK-F03），不一致即显式
    `MEMORY_CONFIRMATION_INVALID` 且不消费 source。
    """
    pending = [
        row
        for row in interrupts
        if row.interrupt_type == "MEMORY_CONFIRMATION"
        and row.status == "WAITING"
        and (now is None or row.expires_at is None or row.expires_at > now)
    ]
    stripped = text.strip()
    match = _ANSWER.fullmatch(stripped)
    short = _SHORT_ANSWER.fullmatch(stripped)
    if not pending:
        reference = UUID(match.group(2)) if match is not None else None
        revoked = [
            row
            for row in interrupts
            if row.interrupt_type == "MEMORY_CONFIRMATION" and row.id == reference
        ]
        if revoked:
            row = revoked[0]
            if (
                match is not None
                and row.status == "WAITING"
                and now is not None
                and row.expires_at is not None
                and row.expires_at <= now
            ):
                # 明确点名一条已过期候选：消费它，让 `_confirm` 按提议期限判 STALE；
                # 不能把这次点名降级成普通消息（模型会替一次"确认"生成反向事实）。
                return PendingConfirmation(
                    row,
                    MemoryConfirmationInput(
                        proposal_id=row.id,
                        action=(
                            "CONFIRM" if match.group(1) == CONFIRM_VERB else "REJECT"
                        ),
                    ),
                )
            observe("memory_confirmation_total", labels={"outcome": "EXPIRED"})
            raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)
        if confirmation is not None:
            # 带候选的 `ask_user`（HUMAN_INPUT）也经网页确认卡片 resume：它的 binding 不是记忆
            # 提议身份，放行给 generic 路径消费（`resolve_generic_interrupts` 按 id 严格匹配）。
            # 没有这类待问答时，binding 仍是「确认了别的东西」的显式过期，不静默降级。
            if _has_pending_human_input(interrupts):
                return None
            # 网页 resume 带了原提议身份，就不能再把它当普通消息：没有可消费的中断只能显式
            # 过期，否则模型会替一次「确认」生成新回复，用户看到的正文和真实写入事实相反。
            observe("memory_confirmation_total", labels={"outcome": "EXPIRED"})
            logger.warning("memory_confirmation_binding_without_pending")
            raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)
        return None
    if len(pending) != 1:
        observe("memory_confirmation_total", labels={"outcome": "INVALID"})
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)
    # 文本渠道（企微等）没有 WebChat 的按钮，用户只回复动词即可；带编号时仍逐项核对，
    # 编号不属于当前 Run 就显式 INVALID。短动词只在"恰有一个待确认"时成立，不会消费别的候选。
    if match is not None:
        if UUID(match.group(2)) != pending[0].id:
            observe("memory_confirmation_total", labels={"outcome": "INVALID"})
            raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)
        action: Literal["CONFIRM", "REJECT"] = (
            "CONFIRM" if match.group(1) == CONFIRM_VERB else "REJECT"
        )
    elif short is not None:
        action = "CONFIRM" if short.group(1) == CONFIRM_VERB else "REJECT"
    else:
        observe("memory_confirmation_total", labels={"outcome": "INVALID"})
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)
    _assert_binding(pending[0], confirmation)
    return PendingConfirmation(
        pending[0],
        MemoryConfirmationInput(proposal_id=pending[0].id, action=action),
    )


def _has_pending_human_input(interrupts: list[RunInterrupt]) -> bool:
    """是否存在等待用户回答的 `ask_user` 挂起（网页确认卡片的消费对象）。

    带候选（点选）与纯自由文本（`options_json` 为空）都属于网页可消费的 `HUMAN_INPUT`，
    因此不按 `options_json` 非空过滤——否则 free_text 问询会被误判为「确认了别的东西」而过期。
    """
    return any(
        row.interrupt_type == "HUMAN_INPUT" and row.status == "WAITING" for row in interrupts
    )


def _assert_binding(interrupt: RunInterrupt, confirmation: ConfirmationBinding | None) -> None:
    """原提议身份逐项复核（锁内、消费之前）：坏提议或不一致一律 INVALID，不消费 source。"""
    if confirmation is None:
        return
    try:
        proposal = MemoryConfirmationProposal.model_validate(interrupt.proposal_json)
    except ValidationError as exc:
        observe("memory_confirmation_total", labels={"outcome": "INVALID"})
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID) from exc
    if (
        proposal.submission_id != confirmation.submission_id
        or proposal.evidence.source_event_id != confirmation.source_event_id
    ):
        observe("memory_confirmation_total", labels={"outcome": "INVALID"})
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)


async def consume_confirmation(
    session: AsyncSession,
    run: RunRecord,
    pending: PendingConfirmation,
    *,
    submission_id: UUID,
    settings: MemoryPolicySettings,
    credential_canaries: tuple[str, ...],
) -> None:
    tenant_id, run_id = run.tenant_id, run.id
    try:
        await _consume_confirmation(session, run, pending, submission_id=submission_id,
            settings=settings, credential_canaries=credential_canaries)
    except (SQLAlchemyError, AppError) as exc:
        outcome = ("EXPIRED" if isinstance(exc, AppError)
            and exc.code == ErrorCode.MEMORY_CONFIRMATION_EXPIRED else "ERROR")
        observe("memory_confirmation_total", labels={"outcome": outcome})
        logger.warning("memory_confirmation_failed", extra={"tenant_id": tenant_id,
            "run_id": str(run_id), "error_type": type(exc).__name__})
        raise


def _stream_type_for(run: RunRecord) -> str | None:
    """Web 面的确认回执不走进度流：它由历史刷新展示，避免与流式正文瞬时重复。

    文本渠道没有历史刷新入口，回执必须作为 `message.delta` 投递。Web 面判定走
    `is_web_surface_channel`（内建 Web 通道 ∪ 已启用的外部平台通道），新增平台
    无需改这里，也不会再把外部平台 Web 通道误判成 IM 文本渠道。
    """
    channel = (run.channel_json or {}).get("type")
    external = web_surface_channels_from_settings(process_settings())
    return None if is_web_surface_channel(channel, external) else "message.delta"


async def _consume_confirmation(
    session: AsyncSession,
    run: RunRecord,
    pending: PendingConfirmation,
    *,
    submission_id: UUID,
    settings: MemoryPolicySettings,
    credential_canaries: tuple[str, ...],
) -> None:
    interrupt = pending.interrupt
    if pending.answer.action == "REJECT":
        result = ConfirmationResult(outcome="REJECTED")
    else:
        if not settings.write_enabled:
            raise AppError(ErrorCode.FORBIDDEN)
        proposal = await validated_proposal(session, run, interrupt)
        result = (
            ConfirmationResult(outcome="STALE")
            if proposal is None
            else await _confirm(
                session, run, proposal, interrupt, submission_id, settings, credential_canaries
            )
        )
    now = await database_now(session)
    _ensure_deadline(run, now)
    payload = result.model_dump(mode="json")
    text = _result_text(result)
    await EventWriter(session).append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        submission_id=submission_id,
        event_type="MEMORY_CONFIRMATION_RESOLVED",
        source_event_id=interrupt.id,
        stream_type=_stream_type_for(run),
        payload={**payload, "proposal_id": str(interrupt.id),
                 "text": text + "\n" + result.model_dump_json(), "delta": text},
    )
    interrupt.status, interrupt.resolved_at, interrupt.update_time = "RESOLVED", now, now
    interrupt.resolution_json = {**payload, "submission_id": str(submission_id)}
    await session.flush()
    after_commit(session, "memory_confirmation_total", labels={"outcome": result.outcome})


async def validated_proposal(
    session: AsyncSession,
    run: RunRecord,
    interrupt: RunInterrupt,
) -> MemoryConfirmationProposal | None:
    """提议必须与它**展示过的** canonical 证据逐项一致；不一致返回 None（调用方显式裁决）。

    消费路径把它判为 `STALE`（提议已失效，不保存）；读取路径（API-15 待确认恢复）把它判为
    数据异常 —— 同一份校验，两个消费者不会各自解释一遍。
    """
    try:
        proposal = MemoryConfirmationProposal.model_validate(interrupt.proposal_json)
        if (proposal.tenant_id, proposal.user_id, proposal.run_id) != (run.tenant_id, run.user_id, run.id):
            raise ValueError("proposal ownership mismatch")
        source = await confirmation_source(session, run, proposal.submission_id)
        shown = await session.scalar(
            select(CanonicalEvent).where(
                CanonicalEvent.tenant_id == run.tenant_id,
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.conversation_id == run.conversation_id,
                CanonicalEvent.is_deleted.is_(False),
                CanonicalEvent.event_type == "MEMORY_CONFIRMATION_REQUIRED",
                CanonicalEvent.payload_json["proposal_id"].astext == str(interrupt.id),
            )
        )
        if (
            source.id != proposal.evidence.source_event_id
            or source.seq != proposal.evidence.source_seq
            or source.payload_json.get("source_scope_revision") != proposal.evidence.source_scope_revision
            or shown is None
            or shown.submission_id != proposal.submission_id
            or shown.payload_json.get("prompt") != interrupt.prompt_text
            or shown.payload_json.get("proposal_hash") != memory_hash(proposal.model_dump(mode="json"))
            or interrupt.expires_at != proposal.expires_at
        ):
            raise ValueError("proposal does not match its displayed canonical evidence")
        return proposal
    except (ValueError, AppError) as exc:
        logger.warning(
            "memory_confirmation_proposal_invalid",
            extra={
                "tenant_id": run.tenant_id,
                "run_id": str(run.id),
                "error_type": type(exc).__name__,
            },
        )
        return None


async def _confirm(
    session: AsyncSession,
    run: RunRecord,
    proposal: MemoryConfirmationProposal,
    interrupt: RunInterrupt,
    submission_id: UUID,
    settings: MemoryPolicySettings,
    credential_canaries: tuple[str, ...],
) -> ConfirmationResult:
    source = await confirmation_source(session, run, submission_id)
    ctx = MemoryWriteContext(
        tenant_id=run.tenant_id,
        user_id=run.user_id,
        actor_type="USER",
        actor_id=str(run.user_id),
        settings=settings,
        credential_canaries=credential_canaries,
        source_run_id=run.id,
        conversation_id=run.conversation_id,
        evidence=proposal.evidence,
        confirmation_event_id=source.id,
        expected_forget_epoch=proposal.forget_epoch,
    )
    now = await database_now(session)
    _ensure_deadline(run, now)
    scope = await session.scalar(
        select(MemoryScope)
        .where(MemoryScope.tenant_id == run.tenant_id, MemoryScope.user_id == run.user_id)
        .with_for_update()
    )
    epoch = scope.forget_epoch if scope is not None else 0
    if proposal.expires_at <= now or epoch != proposal.forget_epoch:
        return ConfirmationResult(outcome="STALE")
    if not await _target_version_matches(session, run, proposal):
        return ConfirmationResult(outcome="STALE")
    outcome = await MemoryService().apply_candidate_in_session(
        session,
        ctx,
        proposal.candidate.normalized(taxonomy_version=1),
        command_id=f"confirmation:{interrupt.id}:{source.id}",
        endpoint="memory.confirmation",
    )
    if outcome.memory_key is None or outcome.status == "CANDIDATE":
        return ConfirmationResult(outcome="STALE")
    return await _saved_result(session, run, outcome.memory_key)


async def _target_version_matches(
    session: AsyncSession, run: RunRecord, proposal: MemoryConfirmationProposal
) -> bool:
    """A confirmation only lands on the slot version it was shown against."""

    if proposal.candidate.memory_kind == "NOTE":
        return proposal.expected_version is None
    key = build_memory_key(proposal.candidate.normalized(taxonomy_version=1))
    row = await session.scalar(
        select(UserMemory)
        .where(
            UserMemory.tenant_id == run.tenant_id,
            UserMemory.user_id == run.user_id,
            UserMemory.memory_key == key,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (row.version if row is not None else None) == proposal.expected_version


async def _saved_result(session: AsyncSession, run: RunRecord, key: str) -> ConfirmationResult:
    stored = await session.scalar(
        select(UserMemory)
        .where(
            UserMemory.tenant_id == run.tenant_id,
            UserMemory.user_id == run.user_id,
            UserMemory.memory_key == key,
        )
        .execution_options(populate_existing=True)
    )
    if stored is None:
        raise RuntimeError("committed confirmation must have a fact")
    return ConfirmationResult(
        outcome="CONFIRMED",
        saved=True,
        memory_key=stored.memory_key,
        version=stored.version,
        expires_at=stored.expires_at,
    )


def _ensure_deadline(run: RunRecord, now: datetime) -> None:
    if run.deadline_at is None or run.deadline_at <= now:
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)


def _result_text(result: ConfirmationResult) -> str:
    if result.outcome == "STALE":
        return "原提议已失效，未保存记忆；请重新展示候选后确认。"
    if result.outcome == "REJECTED":
        return "已拒绝保存该记忆。"
    return "记忆已保存。"
