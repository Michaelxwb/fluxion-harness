"""Canonical Event 写入：conversation.last_seq 行锁单调分配，事件 append-only。"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from muad_agent_core.tools.result_budget import PREVIEW_CAP_BYTES, PREVIEW_SHARE
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import canonical_json
from muad_contracts.tool_events import is_inline_tool_result
from muad_contracts.webchat import WebchatExecutionStatus
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.runtime import CanonicalEvent, Conversation

if TYPE_CHECKING:
    from muad_common import SharedSettings

#: 公开阶段事件：`payload_json` 就是 `WebchatExecutionStatus` 的线格式（无内部字段）。
RUN_STAGE_EVENT = "RUN_STAGE"
RUN_STAGE_STREAM_TYPE = "run.stage"
# The visible failure reply outlives the replay stream. Its role must survive with the message.
FAILURE_RECEIPT_KEY = "failure_receipt"
#: 首次生成的回复代号（design §3.6「reply generation」）：多代替换由 TASK-062 由此递增；
#: 增量行因此**总是显式携带**生成代号，不靠投影侧的缺省兜底。
FIRST_REPLY_GENERATION = 0


def stored_event_payload(
    event_type: str, payload: dict[str, JsonValue], artifact_id: uuid.UUID | None,
) -> dict[str, JsonValue]:
    """Keep the bounded preview directly queryable and store identical inline text once."""
    if event_type != "TOOL_CALL" or artifact_id is not None:
        return payload
    content = payload.get("content")
    max_bytes = 2 * (PREVIEW_CAP_BYTES // PREVIEW_SHARE)
    if (
        not is_inline_tool_result(payload)
        or not isinstance(content, str)
        or len(content) > max_bytes
        or content != payload.get("preview")
        or "content_is_preview" in payload
    ):
        return payload
    # Do not spend more bytes on the marker than the duplicate text saves.
    size = len(content.encode())
    if not len("content_is_preview") - len("content") < size <= max_bytes:
        return payload
    stored = payload.copy()
    del stored["content"]
    stored["content_is_preview"] = True
    return stored


def delta_payload(text: str, *, reply_generation: int = FIRST_REPLY_GENERATION) -> dict[str, Any]:
    """`message.delta` 的 canonical 载荷：合并后的正文 + 生成代号（公开投影按契约读取）。"""
    return {"delta": text, "reply_generation": reply_generation}


@dataclass(slots=True)
class DeltaWindow:
    """模型增量的**有界**合并窗口：时间或字节到任一边界即应 flush（design §3.6/§3.7）。

    窗口从"缓冲里的第一段增量"起算：到界即返回合并文本，由调用方**先提交再推送**；
    `flush_bytes` 同时是单行增量的上界（单个模型块自身超界时按块落库，**不切分**正文）。
    时钟可注入（生产用 `monotonic`，测试用假时钟）：窗口自身不碰 IO，也不持有事务。
    """

    flush_interval_sec: float
    flush_bytes: int
    clock: Callable[[], float] = time.monotonic
    #: 生产窗口首段立即 flush（首字延迟优先）；纯窗口单测保持 False 以验证时间/字节边界。
    flush_first: bool = False
    _parts: list[str] = field(default_factory=list)
    _bytes: int = 0
    _opened_at: float | None = None
    _flushed_once: bool = False

    def __post_init__(self) -> None:
        if not math.isfinite(self.flush_interval_sec) or self.flush_interval_sec <= 0:
            raise ValueError("flush interval must be a finite positive number")
        if self.flush_bytes < 1:
            raise ValueError("flush bytes must be positive")

    def add(self, text: str) -> str | None:
        """追加一段增量；到任一边界返回合并文本（调用方须先提交再推送），否则返回 None。"""
        if not text:
            return None
        if not self._parts:
            self._opened_at = self.clock()
        self._parts.append(text)
        self._bytes += len(text.encode("utf-8"))
        if self.flush_first and not self._flushed_once:
            self._flushed_once = True
            return self.drain()
        if self._bytes >= self.flush_bytes or self.due():
            return self.drain()
        return None

    def due(self) -> bool:
        """时间边界是否到界（字节边界由 `add` 直接判定；空窗口永不"到界"）。"""
        if self._opened_at is None:
            return False
        return self.clock() - self._opened_at >= self.flush_interval_sec

    def drain(self) -> str | None:
        """取走全部缓冲（到界 flush 与终态前 flush 共用）；空窗口返回 None，不产出空事件。"""
        if not self._parts:
            return None
        merged = "".join(self._parts)
        self._parts.clear()
        self._bytes = 0
        self._opened_at = None
        return merged

    @property
    def pending_bytes(self) -> int:
        return self._bytes

    def remaining_seconds(self) -> float | None:
        """距时间边界的剩余秒数；空窗口返回 None（调用方按自己的轮询节拍等待）。"""
        if self._opened_at is None:
            return None
        return max(0.0, self.flush_interval_sec - (self.clock() - self._opened_at))


def delta_window_from_settings(settings: SharedSettings) -> DeltaWindow:
    """装配根注入：窗口参数只来自启动设置（design §3.7 的唯一来源，调用点不另立默认）。"""
    return DeltaWindow(
        flush_interval_sec=settings.stream_delta_flush_interval_ms / 1000.0,
        flush_bytes=settings.stream_delta_flush_bytes,
        flush_first=True,
    )


@dataclass(frozen=True, slots=True)
class EventAppend:
    """批量追加的一条事件（与 `EventWriter.append` 同参；同一事务、同一会话）。"""

    tenant_id: str
    conversation_id: uuid.UUID
    run_id: uuid.UUID
    event_type: str
    payload: dict[str, Any]
    submission_id: uuid.UUID | None = None
    stream_type: str | None = None
    artifact_id: uuid.UUID | None = None
    source_event_id: uuid.UUID | None = None
    event_id: uuid.UUID | None = None

    @classmethod
    def run_stage(
        cls, tenant_id: str, conversation_id: uuid.UUID, run_id: uuid.UUID,
        status: WebchatExecutionStatus,
    ) -> EventAppend:
        return cls(
            tenant_id, conversation_id, run_id, RUN_STAGE_EVENT,
            status.model_dump(mode="json", exclude_none=status.stage in ("RUNNING", "WAITING_TOOL")),
            stream_type=RUN_STAGE_STREAM_TYPE,
        )


class EventWriter:
    """事务内使用；随事务提交/回滚，回滚不留事件、不推 seq。"""

    def __init__(self, session: AsyncSession, *, allow_deleted_conversation: bool = False) -> None:
        self._session = session
        self._allow_deleted_conversation = allow_deleted_conversation

    async def append_many(
        self, entries: Sequence[EventAppend], *, last_message_at: datetime | None = None
    ) -> tuple[int, ...]:
        """同事务内为同一租户和会话批量分配序号，按 append 的规则去重和检查冲突。
        仅在实际分配新序号时同步更新传入的会话活跃时间。
        """
        if not entries:
            return ()
        seqs: list[int | None] = [None] * len(entries)
        missing: list[int] = []
        for index, entry in enumerate(entries):
            if entry.source_event_id is None:
                missing.append(index)
                continue
            existing = await self._source_event(
                entry.tenant_id, entry.conversation_id, entry.source_event_id
            )
            if existing is None:
                missing.append(index)
                continue
            if (
                existing.run_id != entry.run_id
                or existing.event_type != entry.event_type
                or canonical_json(existing.payload_json) != canonical_json(entry.payload)
            ):
                raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
            seqs[index] = int(existing.seq)
        if missing:
            allocated = await self._next_seq_range(
                entries[0].tenant_id, entries[0].conversation_id, len(missing), last_message_at
            )
            for index, seq in zip(missing, allocated, strict=True):
                entry = entries[index]
                self._session.add(
                    CanonicalEvent(
                        id=entry.event_id or uuid.uuid4(),
                        tenant_id=entry.tenant_id,
                        conversation_id=entry.conversation_id,
                        run_id=entry.run_id,
                        seq=seq,
                        submission_id=entry.submission_id,
                        stream_type=entry.stream_type,
                        event_type=entry.event_type,
                        payload_json=stored_event_payload(entry.event_type, entry.payload, entry.artifact_id),
                        artifact_id=entry.artifact_id,
                        source_event_id=entry.source_event_id,
                    )
                )
                seqs[index] = seq
        return tuple(int(seq) for seq in seqs if seq is not None)

    async def _next_seq_range(
        self, tenant_id: str, conversation_id: uuid.UUID, count: int, last_message_at: datetime | None
    ) -> tuple[int, ...]:
        # 主键定位后复核租户，收尾事件仍允许在已软删的会话上分配序号。
        statement = sa.update(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.tenant_id.is_not_distinct_from(tenant_id),
        )
        if not self._allow_deleted_conversation:
            statement = statement.where(Conversation.is_deleted.is_(False))
        if last_message_at is not None:
            statement = statement.values(last_message_at=last_message_at)
        last = await self._session.scalar(
            statement
            .values(last_seq=Conversation.last_seq + count, update_time=sa.func.now())
            .returning(Conversation.last_seq)
        )
        if last is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return tuple(range(int(last) - count + 1, int(last) + 1))

    async def append(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        event_type: str,
        payload: dict[str, Any],
        submission_id: uuid.UUID | None = None,
        stream_type: str | None = None,
        artifact_id: uuid.UUID | None = None,
        source_event_id: uuid.UUID | None = None,
        event_id: uuid.UUID | None = None,
    ) -> int:
        entry = EventAppend(
            tenant_id=tenant_id, conversation_id=conversation_id, run_id=run_id,
            event_type=event_type, payload=payload, submission_id=submission_id,
            stream_type=stream_type, artifact_id=artifact_id, source_event_id=source_event_id,
            event_id=event_id,
        )
        (seq,) = await self.append_many((entry,))
        return seq

    async def _source_event(
        self, tenant: str, conversation_id: uuid.UUID, source_id: uuid.UUID
    ) -> CanonicalEvent | None:
        await self._session.execute(
            sa.select(Conversation.id)
            .where(
                Conversation.id == conversation_id,
                Conversation.tenant_id.is_not_distinct_from(tenant),
                Conversation.is_deleted.is_(False),
            )
            .with_for_update()
        )
        event: CanonicalEvent | None = await self._session.scalar(
            sa.select(CanonicalEvent).where(
                CanonicalEvent.source_event_id == source_id,
                CanonicalEvent.tenant_id == tenant,
                # 与 uq_canonical_event_source 的部分索引谓词保持一致。
                CanonicalEvent.is_deleted == sa.false(),
            )
        )
        return event

    async def list_events(
        self,
        conversation_id: uuid.UUID,
        *,
        tenant_id: str | None = None,
        submission_id: uuid.UUID | None = None,
        after_seq: int = 0,
        limit: int = 1000,
    ) -> list[CanonicalEvent]:
        """历史查询：seq 升序稳定；可按 submission 过滤（重放）；租户过滤防止跨租户读取。"""
        conditions = [
            CanonicalEvent.conversation_id == conversation_id,
            CanonicalEvent.seq > after_seq,
        ]
        if tenant_id is not None:
            conditions.append(CanonicalEvent.tenant_id == tenant_id)
        if submission_id is not None:
            conditions.append(CanonicalEvent.submission_id == submission_id)
        rows = await self._session.execute(
            sa.select(CanonicalEvent).where(*conditions).order_by(CanonicalEvent.seq).limit(limit)
        )
        return list(rows.scalars().all())

    async def append_run_stage(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        status: WebchatExecutionStatus,
    ) -> int:
        """阶段投影行：Console 与 Gateway 两个入口读同一行、同一词表（design §3.2）。

        载荷由契约 DTO 直接序列化（`extra=forbid`），工具参数/密钥/原始推理/正文都不经此路；
        与产生它的 Run 行状态在**同一事务**提交（调用方的事务边界）。
        """
        stage = EventAppend.run_stage(tenant_id, conversation_id, run_id, status)
        (seq,) = await self.append_many((stage,))
        return seq
