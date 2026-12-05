"""Append the canonical answer/close fact for normal human questions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.runtime import RunInterrupt, RunRecord
from .human_input_parser import _raw_question
from .run_events import EventWriter

HUMAN_INPUT_RESOLVED = "HUMAN_INPUT_RESOLVED"
ANSWERED = "ANSWERED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"
#: 事实里只留模型注记会读的前缀；完整回答原文在入站消息里，不在这里重复放大。
MAX_PAYLOAD_INPUT_CHARS = 240


def resolved_payload(
    interrupt: RunInterrupt,
    *,
    outcome: str,
    selections: Sequence[Mapping[str, Any]] = (),
    custom: Sequence[str] = (),
    input_text: str = "",
    free_text: bool = False,
    submission_id: UUID | None = None,
) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "interrupt_id": str(interrupt.id),
        "submission_id": str(submission_id) if submission_id is not None else None,
        "question": interrupt.prompt_text,
        # 模型侧事实只带原始问题；完整 prompt 含选项，容易被误读成“自定义数字=选项号”。
        "raw_question": _raw_question(interrupt),
        "selections": [dict(item) for item in selections],
        "custom": list(custom),
        "input_text": input_text[:MAX_PAYLOAD_INPUT_CHARS],
        "free_text": free_text,
    }


async def append_human_input_resolved(
    session: AsyncSession,
    run: RunRecord,
    interrupt: RunInterrupt,
    *,
    outcome: str,
    selections: Sequence[Mapping[str, Any]] = (),
    custom: Sequence[str] = (),
    input_text: str = "",
    free_text: bool = False,
    submission_id: UUID | None = None,
) -> None:
    """Write the fact in the caller's transaction; no stream_type for SSE."""
    await EventWriter(session).append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type=HUMAN_INPUT_RESOLVED,
        payload=resolved_payload(
            interrupt,
            outcome=outcome,
            selections=selections,
            custom=custom,
            input_text=input_text,
            free_text=free_text,
            submission_id=submission_id,
        ),
        submission_id=submission_id,
        source_event_id=interrupt.id,
    )


__all__ = [
    "ANSWERED",
    "CANCELLED",
    "EXPIRED",
    "HUMAN_INPUT_RESOLVED",
    "MAX_PAYLOAD_INPUT_CHARS",
    "append_human_input_resolved",
    "resolved_payload",
]
