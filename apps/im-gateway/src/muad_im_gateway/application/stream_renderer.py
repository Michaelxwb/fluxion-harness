"""Runtime SSE 事件 → IM 出站动作（design §3.4.1 SSE 事件处理 / §3.4.2 文案映射）。

规则：
- `message.delta` 按 SDK 最小发送间隔节流合并（时间维度，不按字符数硬切）；
- `interrupt.required` 只 flush 已缓冲正文并停段；有持久出站能力的通道由投递泵唯一发送
  问题正文，其余通道仍由这里发送 Runtime 给的 `text_prompt`/`options`；
- `task.accepted` / `run.completed` / `run.failed` 只 finalize 一次；
- `run.completed(status=CANCELLED)` 显示已停止；`run.failed(RUN_ABANDONED)` 用终态文案；
- `artifact.created` 只给摘要（不提供 IM 下载入口），不展示内部 Tool/Secret。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from muad_api.error_codes import ErrorCode
from muad_logging import get_logger

from .sse import SseEvent

logger = get_logger(__name__)

#: 正文合并窗口：每帧携带的是**累积全文**，窗口只决定客户端多久看到一次增长。
#: 企微限「同一会话 30 条/分钟」，窗口与状态节拍（`im.progress_interval_sec`）合起来不能超；
#: 0.5s 的旧值等于 120 帧/分钟，实测会被服务端限流成「攒着一次刷」。
DELTA_FLUSH_INTERVAL_SEC = 2.0
CANCELLED_STATUS = "CANCELLED"
RUN_ABANDONED_CODE = "RUN_ABANDONED"


STREAM_KIND = "stream"
TEXT_KIND = "text"
FINALIZE_KIND = "finalize"


@dataclass(frozen=True)
class RenderAction:
    """渲染结果：由调用方落到渠道适配器（stream / text / finalize）。"""

    kind: str
    text: str = ""


class StreamRenderer:
    """把一次 Run 的 SSE 事件序列渲染成有序出站动作（有状态、可单测）。"""

    def __init__(
        self,
        *,
        flush_interval_sec: float = DELTA_FLUSH_INTERVAL_SEC,
        clock: Callable[[], float] = time.monotonic,
        message_for: Callable[[str], str] | None = None,
        system_text: Callable[[str], str] | None = None,
        question_via_pump: bool = False,
    ) -> None:
        self._flush_interval_sec = flush_interval_sec
        self._clock = clock
        self._message_for = message_for
        self._system_text = system_text
        #: 该通道有持久出站能力时，问题正文只由 Runtime 投递泵发送，SSE 只停段。
        self._question_via_pump = question_via_pump
        self._buffer: list[str] = []
        self._last_flush_at = 0.0
        self._has_output = False
        self._finalized = False
        self.awaiting_input = False

    @property
    def has_output(self) -> bool:
        return self._has_output

    @property
    def finalized(self) -> bool:
        return self._finalized

    def apply(self, event: SseEvent) -> tuple[RenderAction, ...]:
        handlers = {
            "message.delta": self._on_delta,
            "interrupt.required": self._on_interrupt,
            "memory.confirmation_required": self._on_interrupt,
            "task.accepted": self._on_task_accepted,
            "artifact.created": self._on_artifact,
            "run.completed": self._on_completed,
            "run.failed": self._on_failed,
        }
        handler = handlers.get(event.type)
        if handler is None:
            return ()
        return handler(event)

    def flush(self) -> tuple[RenderAction, ...]:
        """把缓冲文本作为一次 stream 动作送出（无缓冲则无动作）。"""
        if not self._buffer:
            return ()
        text = "".join(self._buffer)
        self._buffer.clear()
        self._has_output = True
        self._last_flush_at = self._clock()
        return (RenderAction(STREAM_KIND, text),)

    def finalize(self) -> tuple[RenderAction, ...]:
        """收尾：幂等，只出一次 finalize（附带 flush）。"""
        if self._finalized:
            return ()
        actions = (*self.flush(), RenderAction(FINALIZE_KIND))
        self._finalized = True
        return actions

    def _on_delta(self, event: SseEvent) -> tuple[RenderAction, ...]:
        delta = str((event.data or {}).get("delta") or "")
        if not delta:
            return ()
        if not self._buffer:
            self._last_flush_at = self._clock()  # 开窗：首个 delta 只起算间隔
        self._buffer.append(delta)
        if self._clock() - self._last_flush_at < self._flush_interval_sec:
            return ()
        return self.flush()

    def _on_interrupt(self, event: SseEvent) -> tuple[RenderAction, ...]:
        self.awaiting_input = True
        if self._question_via_pump:
            # 有持久出站能力：问题正文由 Runtime 投递泵按稳定交付键唯一发送。
            return self.flush()
        data = event.data or {}
        actions = list(self.flush())
        # 文本渠道优先用 Runtime 给的排版版本（字段空行分隔）；旧事件/普通中断回落到 prompt。
        prompt = str(data.get("text_prompt") or data.get("prompt") or "").strip()
        if prompt:
            actions.append(RenderAction(TEXT_KIND, prompt))
        raw_options = data.get("options")
        options = (
            [str(option) for option in raw_options if str(option).strip()]
            if isinstance(raw_options, (list, tuple))
            else []
        )
        if options:
            actions.append(RenderAction(TEXT_KIND, "\n".join(options)))
        self._has_output = self._has_output or bool(prompt or options)
        return tuple(actions)

    def _on_task_accepted(self, event: SseEvent) -> tuple[RenderAction, ...]:
        message = str((event.data or {}).get("message") or "").strip() or self._system(
            "task_accepted"
        )
        # 先把受理文案写入当前回复，再发唯一终帧；否则已关闭的 ReplySession
        # 会把文案降级成另一条 reply_text，导致同一条入站消息出现两个 finish 帧。
        actions = list(self.flush())
        actions.append(RenderAction(TEXT_KIND, message))
        self._finalized = True
        actions.append(RenderAction(FINALIZE_KIND))
        return tuple(actions)

    def _on_artifact(self, event: SseEvent) -> tuple[RenderAction, ...]:
        # 只给摘要：不使用 artifact_id 生成任何下载入口/链接
        preview = str((event.data or {}).get("preview") or "").strip()
        if not preview:
            logger.debug("artifact_created_without_preview")
            return ()
        return (RenderAction(TEXT_KIND, preview),)

    def _on_completed(self, event: SseEvent) -> tuple[RenderAction, ...]:
        data = event.data or {}
        status = str(data.get("status") or "")
        if status == CANCELLED_STATUS:
            return (*self.finalize(), RenderAction(TEXT_KIND, self._system("stopped")))
        final_text = str(data.get("final_text") or "").strip()
        actions = list(self.finalize())
        if final_text and not self._has_output:
            actions.append(RenderAction(TEXT_KIND, final_text))
        return tuple(actions)

    def _on_failed(self, event: SseEvent) -> tuple[RenderAction, ...]:
        code = str((event.data or {}).get("error_code") or "")
        if code == RUN_ABANDONED_CODE:
            text = self._system("broken_stream")
        else:
            text = self._message_for(code) if self._message_for is not None else ""
            if not text:
                text = self._fallback_error_text(code)
        return (*self.finalize(), RenderAction(TEXT_KIND, text))

    def _fallback_error_text(self, code: str) -> str:
        default = str(ErrorCode.COMMON_INTERNAL_ERROR)
        if self._message_for is not None:
            return self._message_for(default)
        return ""

    def _system(self, key: str) -> str:
        """Fixed user-visible text; production injects the reply-locale catalog."""
        if self._system_text is not None:
            return self._system_text(key)
        # No catalog injected (direct unit construction): expose the missing wiring
        # instead of silently falling back to a hardcoded language.
        return key
