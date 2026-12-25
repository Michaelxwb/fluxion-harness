"""Persist a normal user question at the existing complete-round boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID, uuid4, uuid5

from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.recovery import COMMAND_REVIEW_PENDING_CODE
from muad_agent_core.agent.suspension import SuspensionRequest
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolError, ToolResult
from muad_api import AppError
from muad_api.activity_messages import activity_messages
from muad_contracts import RunStatus
from muad_logging.redaction import redact_text

from ..infrastructure.db import SessionFactory
from ..infrastructure.models.runtime import RunInterrupt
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
    避免同一 Run 的多条审核因共用退化键而被 ``session.get`` 跳过、静默丢失。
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
        if progress.pending_reviews:
            await self._suspend_command_review(progress)
            return
        request = self._question
        if request is None:
            raise RuntimeError("question was not staged")
        with active_yield_scope() as yield_scope:
            async with self._factory.begin() as session:
                run, saved, now, cancelled = await locked_confirmation_execution(
                    session, self._identity
                )
                if cancelled:
                    return
                progress_row = await _write_checkpoint(session, run, saved, progress, now)
                options = [
                    {"id": item["id"], "name": item["label"]} for item in self._options
                ]
                prompt = _question_with_options(
                    request.prompt,
                    options,
                    multi_select=self._multi_select,
                    locale=await read_reply_locale(session, run, self._submission) or self._locale,
                )
                session.add(
                    RunInterrupt(
                        id=request.interrupt_id,
                        tenant_id=run.tenant_id,
                        run_id=run.id,
                        conversation_id=run.conversation_id,
                        interrupt_type=request.reason,
                        prompt_text=prompt,
                        status="WAITING",
                        options_json=options,
                        proposal_json={
                            "multi_select": self._multi_select,
                            "question": request.prompt,
                        },
                        expires_at=run.deadline_at,
                    )
                )
                yield_scope.begin()
                run.status, run.lease_owner, run.lease_until, run.update_time = (
                    RunStatus.WAITING_INPUT,
                    None,
                    None,
                    now,
                )
                writer = EventWriter(session)
                event_id = uuid4()
                progress_row.context_upto_seq = await writer.append(
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    submission_id=self._submission,
                    event_type="ASSISTANT_MESSAGE",
                    payload={"text": prompt},
                    event_id=event_id,
                    stream_type="message.completed",
                )
                await writer.append_run_stage(
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    status=project_execution_status(run),
                )
                await _notify_waiting_confirmation(
                    session, run=run, interrupt_id=request.interrupt_id, event_id=event_id
                )

    async def _suspend_command_review(self, progress: RunnerCheckpoint) -> None:
        """审核待确认挂起：串行逐条呈现待确认文本提示（文本回复批准/拒绝），不聚合命令内容。"""
        review = progress.pending_reviews[0]
        frozen = review.get("frozen_args")
        # 送审文本优先用裁决时的口径（skill 的 --command 已被抽成命令本体）；
        # 仅当为空（如纯 execute 未带命令）时才退回冻结参数里的 command。
        command_text = str(review.get("final_command_text") or "")
        if not command_text and isinstance(frozen, Mapping):
            command_text = str(frozen.get("command", ""))
        reason = str(review.get("reason", ""))
        async with self._factory.begin() as session:
            run, saved, now, cancelled = await locked_confirmation_execution(
                session, self._identity
            )
            if cancelled:
                # 行锁期间收到取消：`locked_confirmation_execution` 已收尾取消，不再挂起。
                return
            review_call_id = str(review.get("tool_call_id", ""))
            # 稳定 id：同一 Run 的同一条待审批命令重入挂起时复用；无关联键则退回随机 id。
            interrupt_id, event_id = command_review_ids(run.id, review_call_id)
            # 方案甲：转人工挂起前，为本回合每条被 review 拦下的命令补一条 canonical
            # TOOL_CALL 合成结果（待审批、未执行），让完整回合校验(声明:结果 1:1)通过，
            # 并把"故意未执行"变成可追踪状态。只写 canonical 事件、不写审计行——审计按
            # (run_id, tool_call_id) 幂等(ON CONFLICT DO NOTHING)，此处写会吞掉批准重放后
            # 真实执行的那条审计。结果码进"合成/未执行"集中白名单，恢复/计数/限流/收尾一致排除。
            await self._emit_review_pending_events(session, run, progress)
            progress_row = await _write_checkpoint(session, run, saved, progress, now)
            prompt = command_review_prompt(command_text, reason)
            if await session.get(RunInterrupt, interrupt_id) is None:
                session.add(
                    RunInterrupt(
                        id=interrupt_id,
                        tenant_id=run.tenant_id,
                        run_id=run.id,
                        conversation_id=run.conversation_id,
                        interrupt_type=COMMAND_REVIEW_INTERRUPT,
                        prompt_text=prompt,
                        status="WAITING",
                        # 文本问答无固定选项；命令/原因/tool_call_id 存入 proposal。tool_call_id
                        # 是"人工裁决 → 待重放命令"的稳定关联键，恢复时据此回填 review_outcome。
                        options_json=[],
                        proposal_json={
                            "command": command_text,
                            "reason": reason,
                            "tool_call_id": str(review.get("tool_call_id", "")),
                        },
                        expires_at=run.deadline_at,
                    )
                )
            run.status, run.lease_owner, run.lease_until, run.update_time = (
                RunStatus.WAITING_INPUT,
                None,
                None,
                now,
            )
            writer = EventWriter(session)
            # 题干就是一条普通助手消息：与普通 ask_user 文本问答同构，历史与 SSE
            # 读同一份 canonical 事实，客户端不需要解析卡片或调用 Run 专有 resume 接口。
            # source_event_id 复用同一稳定键：重入挂起时命中去重，不重复落提示。
            progress_row.context_upto_seq = await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                submission_id=self._submission,
                event_type="ASSISTANT_MESSAGE",
                payload={"text": prompt},
                event_id=event_id,
                source_event_id=event_id,
                stream_type="message.completed",
            )
            await writer.append_run_stage(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                status=project_execution_status(run),
            )
            await _notify_waiting_confirmation(
                session, run=run, interrupt_id=interrupt_id, event_id=event_id
            )

    async def _emit_review_pending_events(
        self, session: Any, run: Any, progress: RunnerCheckpoint
    ) -> None:
        """为每条待审批命令补一条 canonical TOOL_CALL 合成结果（待审批、未执行）。

        review 挂起的语义是"已声明、故意不执行"，默认没有结果事件，会让完整回合校验
        (声明:结果 1:1) 抛 ValueError。这里补一条结果：状态 BLOCKED、错误码
        COMMAND_REVIEW_PENDING、handler_entered=False、不计失败/不进限流窗口/不作收尾
        决定性失败（见 recovery 的集中集合）。**只写 canonical 事件，不写审计行**，避免
        批准重放后真实执行的审计被幂等 ON CONFLICT 吞掉。
        """
        writer = EventWriter(session)
        for review in progress.pending_reviews:
            call_id = review.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            frozen = review.get("frozen_args")
            frozen_map = frozen if isinstance(frozen, Mapping) else {}
            tool_name = str(review.get("tool_name") or frozen_map.get("tool_name") or "execute")
            command = str(frozen_map.get("command", ""))
            preview = redact_text(
                f"[待人工审批] 命令未执行，等待确认：{command}"
            )
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                submission_id=self._submission,
                event_type="TOOL_CALL",
                # 稳定 source_event_id：同一命令重复挂起(多回合逐条呈现)时不重复落事件。
                source_event_id=uuid5(_REVIEW_PENDING_NAMESPACE, call_id),
                payload={
                    "tool_call_id": call_id,
                    "tool_name": tool_name,
                    "state": "COMPLETED",
                    "status": "BLOCKED",
                    "handler_entered": False,
                    "content": preview,
                    "preview": preview,
                    "outcome": {
                        "business_status": "BLOCKED",
                        "failure_layer": "NONE",
                        "error_code": COMMAND_REVIEW_PENDING_CODE,
                        "retryable": False,
                    },
                },
                # 不设 stream_type：这是仅供完整性校验/恢复的内部 canonical 事实，
                # 不作为 tool.completed 流事件推前端——前端"待审批"语义由同回合的
                # ASSISTANT_MESSAGE 文本提示承载，避免把 BLOCKED 误渲染成执行失败。
            )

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
