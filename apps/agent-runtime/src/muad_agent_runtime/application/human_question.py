"""Persist a normal user question at the existing complete-round boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID, uuid4, uuid5

from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.suspension import SuspensionRequest
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolError, ToolResult
from muad_api import AppError
from muad_api.activity_messages import activity_messages
from muad_contracts import RunStatus
from muad_logging.redaction import redact_text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactory
from ..infrastructure.models.runtime import RunInterrupt, RunRecord
from .adjudication.card import COMMAND_REVIEW_INTERRUPT, command_review_prompt
from .async_tools.continuation_service import (
    ExecutionIdentity,
    _write_checkpoint,
    active_yield_scope,
)
from .checkpoint import _notify_waiting_confirmation
from .execution_status import project_execution_status
from .memory_confirmation import MemoryConfirmationService
from .memory_proposals import locked_confirmation_execution
from .reply_locale import read_reply_locale
from .run_events import EventWriter
from .suspension_slot import HumanReservation, SuspensionSlot

#: 待审批合成结果事件的 source_event_id 命名空间（固定，保证同一命令幂等）。
_REVIEW_PENDING_NAMESPACE = UUID("6f3b9c1e-2a47-4d8b-9e5a-0c7d3f1b2a90")


def command_review_interrupt_id(run_id: object, call_id: str) -> UUID:
    """命令审核中断的稳定 id：同一 Run 的同一条命令重入挂起时复用，避免重复中断。"""
    return uuid5(_REVIEW_PENDING_NAMESPACE, f"command-review-interrupt:{run_id}:{call_id}")


def command_review_prompt_event_id(run_id: object, call_id: str) -> UUID:
    """命令审核提示事件的稳定 id/source_event_id：重入挂起时命中去重，不重复提示。"""
    return uuid5(_REVIEW_PENDING_NAMESPACE, f"command-review-prompt:{run_id}:{call_id}")


def command_review_ids(run_id: object, call_id: str) -> tuple[UUID, UUID]:
    """返回 (interrupt_id, prompt_event_id)。

    call_id 非空时两者稳定（重入挂起幂等）；为空（异常代理缺关联键）时退回随机 id，
    避免同一 Run 的多条审核共用退化键而被去重。
    代价是异常路径放弃重入幂等（重启可能重复插入中断/提示）——宁可重复也不静默丢。
    """
    if not call_id:
        return uuid4(), uuid4()
    return (
        command_review_interrupt_id(run_id, call_id),
        command_review_prompt_event_id(run_id, call_id),
    )


class HumanQuestion:
    def __init__(
        self,
        factory: SessionFactory,
        identity: ExecutionIdentity,
        submission_id: UUID,
        memory: MemoryConfirmationService | None,
        *,
        flush_pending: Callable[[], Awaitable[None]] | None = None,
        suspension_slot: SuspensionSlot | None = None,
        locale: str = "zh-CN",
        reserve_human: Callable[[str], bool] | None = None,
        release_human: Callable[[str], None] | None = None,
    ) -> None:
        self._factory = factory
        self._identity = identity
        self._submission = submission_id
        self._memory = memory
        self._flush_pending = flush_pending
        self._locale = locale
        self._reservation = HumanReservation("human_question", suspension_slot, reserve_human, release_human)
        self._question: SuspensionRequest | None = None
        #: 模型自带的候选项（`[{id, label}]`）；只作建议，任何非空回答都由模型结合题干解释。
        self._options: list[dict[str, str]] = []
        self._multi_select: bool = False

    @property
    def suspend_request(self) -> SuspensionRequest | None:
        if self._memory is not None and self._memory.suspend_request is not None:
            return self._memory.suspend_request
        return self._question

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="ask_user",
            description=(
                "Pause and ask the user for information required to continue. Provide `options` "
                "(id + label) as suggestions when a few choices are likely; the interface adds "
                "position numbers, so write each label as the answer itself. Omit `options` for a "
                "free-form typed answer. The user may reply with a number, an option label, or "
                "their own answer: every non-empty reply is accepted and you must interpret it "
                "against the question. Set `multi_select` true when the user may pick several "
                "options at once. This channel does not accept an `input_schema`. After the "
                "answer is available, continue the original task with it. If the user defers or "
                "declines to answer now, acknowledge briefly and end this turn: the question is "
                "closed; do not repeat it and do not tell the user to send /stop. If the answer "
                "confirms a pending action, execute it immediately; do not ask for another "
                "confirmation."
            ),
            input_schema={
                "type": "object",
                "required": ["question"],
                "additionalProperties": False,
                "properties": {
                    "question": {"type": "string", "minLength": 1, "maxLength": 1500},
                    "options": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 10,
                        "items": {
                            "type": "object",
                            "required": ["id", "label"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                                "label": {"type": "string", "minLength": 1, "maxLength": 200},
                            },
                        },
                    },
                    "multi_select": {"type": "boolean", "default": False},
                },
            },
            effect=ToolEffect.READ,
            handler=self.ask,
        )

    async def ask(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        question = arguments.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 1500:
            raise ToolError("COMMON_VALIDATION_ERROR", "Provide a short question.")
        options = _parse_options(arguments.get("options"))
        raw_multi_select = arguments.get("multi_select", False)
        if not isinstance(raw_multi_select, bool):
            raise ToolError("COMMON_VALIDATION_ERROR", "multi_select must be a boolean")
        if self.suspend_request is not None:
            raise ToolError("COMMON_CONFLICT", "A request for user input is already staged.")
        try:
            await self._reservation.claim()
        except AppError as exc:
            raise ToolError(str(exc.code), "A long-running skill or user question is pending.") from exc
        try:
            self._options = options
            # multi_select 只有在给了选项时才有意义；无选项本就是自由文本。
            self._multi_select = bool(raw_multi_select) and bool(options)
            self._question = SuspensionRequest(
                uuid4(), "HUMAN_INPUT", redact_text(question.strip())
            )
        except BaseException:
            await self._reservation.release()
            raise
        return ToolResult('{"waiting_for_user":true}')

    async def suspend(self, progress: RunnerCheckpoint) -> None:
        try:
            await self._suspend_impl(progress)
        finally:
            await self._reservation.release()

    async def _suspend_impl(self, progress: RunnerCheckpoint) -> None:
        # 挂起会直接写 checkpoint，必须在取得 Run 锁前提交本轮 TOOL_CALL。
        if self._flush_pending is not None:
            await self._flush_pending()
        if self._memory is not None and self._memory.suspend_request is not None:
            await self._memory.suspend(progress)
            return
        request = self._question
        if request is None and not progress.pending_reviews:
            raise RuntimeError("question was not staged")
        with active_yield_scope() as yield_scope:
            async with self._factory.begin() as session:
                run, saved, now, cancelled = await locked_confirmation_execution(session, self._identity)
                if cancelled:
                    return
                progress_row = await _write_checkpoint(session, run, saved, progress, now)
                if request is None:
                    interrupt_id, event_id, prompt = await _save_command_review(
                        session, run, progress.pending_reviews[0],
                    )
                else:
                    interrupt_id, event_id = request.interrupt_id, uuid4()
                    prompt = await self._save_question(session, run, request)
                yield_scope.begin()
                run.status = RunStatus.WAITING_INPUT
                run.lease_owner = run.lease_until = None
                run.update_time = now
                writer = EventWriter(session)
                progress_row.context_upto_seq = await writer.append(
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    submission_id=self._submission,
                    event_type="ASSISTANT_MESSAGE",
                    payload={"text": prompt},
                    event_id=event_id,
                    source_event_id=event_id if request is None else None,
                    stream_type="message.completed",
                )
                await writer.append_run_stage(
                    tenant_id=run.tenant_id, conversation_id=run.conversation_id,
                    run_id=run.id, status=project_execution_status(run),
                )
                await _notify_waiting_confirmation(
                    session, run=run, interrupt_id=interrupt_id, event_id=event_id,
                )

    async def _save_question(
        self, session: AsyncSession, run: RunRecord, request: SuspensionRequest,
    ) -> str:
        options = [{"id": item["id"], "name": item["label"]} for item in self._options]
        prompt = _question_with_options(
            request.prompt, options, multi_select=self._multi_select,
            locale=await read_reply_locale(session, run, self._submission) or self._locale,
        )
        session.add(RunInterrupt(
            id=request.interrupt_id,
            tenant_id=run.tenant_id,
            run_id=run.id,
            conversation_id=run.conversation_id,
            interrupt_type=request.reason,
            prompt_text=prompt,
            status="WAITING",
            options_json=options,
            proposal_json={"multi_select": self._multi_select, "question": request.prompt},
            expires_at=run.deadline_at,
        ))
        return prompt


async def _save_command_review(
    session: AsyncSession, run: RunRecord, review: Mapping[str, object],
) -> tuple[UUID, UUID, str]:
    """按裁决时的命令文本逐条提示，同一命令重入时复用中断和提示事件身份。"""
    frozen = review.get("frozen_args")
    command_text = str(review.get("final_command_text") or "")
    if not command_text and isinstance(frozen, Mapping):
        command_text = str(frozen.get("command", ""))
    reason = str(review.get("reason", ""))
    call_id = str(review.get("tool_call_id", ""))
    interrupt_id, event_id = command_review_ids(run.id, call_id)
    prompt = command_review_prompt(command_text, reason)
    await session.execute(
        insert(RunInterrupt).values(
            id=interrupt_id,
            tenant_id=run.tenant_id,
            run_id=run.id,
            conversation_id=run.conversation_id,
            interrupt_type=COMMAND_REVIEW_INTERRUPT,
            prompt_text=prompt,
            status="WAITING",
            options_json=[],
            proposal_json={"command": command_text, "reason": reason, "tool_call_id": call_id},
            expires_at=run.deadline_at,
        ).on_conflict_do_nothing(index_elements=[RunInterrupt.id])
    )
    return interrupt_id, event_id, prompt


def _parse_options(raw: Any) -> list[dict[str, str]]:
    """校验并规范化模型传入的候选：`[{id, label}]` → `[{id, label}]`，id 必须唯一。

    非法结构一律显式失败（不静默丢弃），否则用户会看到一张点不了的卡片。
    """
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise ToolError("COMMON_VALIDATION_ERROR", "options must be a non-empty array")
    if len(raw) > 10:
        raise ToolError("COMMON_VALIDATION_ERROR", "at most 10 options are allowed")
    parsed: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise ToolError("COMMON_VALIDATION_ERROR", "each option must be an object")
        option_id = item.get("id")
        label = item.get("label")
        if not isinstance(option_id, str) or not option_id.strip() or len(option_id) > 64:
            raise ToolError("COMMON_VALIDATION_ERROR", "each option needs a short id")
        if not isinstance(label, str) or not label.strip() or len(label) > 200:
            raise ToolError("COMMON_VALIDATION_ERROR", "each option needs a short label")
        option_id = option_id.strip()
        if option_id in seen:
            raise ToolError("COMMON_VALIDATION_ERROR", "option ids must be distinct")
        seen.add(option_id)
        parsed.append({"id": option_id, "label": label})
    return parsed


def _question_with_options(
    prompt: str,
    options: list[dict[str, str]],
    *,
    multi_select: bool,
    locale: str,
) -> str:
    activity = activity_messages(locale)
    lines = [prompt.strip()]
    if options:
        lines.append("")
        lines.extend(
            f"{number}. {item['name']}"
            for number, item in enumerate(options, start=1)
        )
    lines.append("")
    if not options:
        lines.append(activity.fixed("human_input_clarify_free"))
    elif multi_select:
        lines.append(activity.fixed("human_input_clarify_multi"))
    else:
        lines.append(activity.fixed("human_input_clarify_select"))
    lines.append(activity.fixed("human_input_clarify_stop"))
    return "\n".join(lines)
