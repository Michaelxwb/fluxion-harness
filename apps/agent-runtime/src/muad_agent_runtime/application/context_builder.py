"""Rebuild canonical history and summaries; memory is loaded at the request boundary."""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any

import sqlalchemy as sa
from muad_agent_core.agent import recovery
from muad_agent_core.agent.recovery import COMMAND_REVIEW_PENDING_CODE
from muad_agent_core.context.compactor import Group, split_groups, split_protected_prefix
from muad_agent_core.context.plan import MessageOrigin
from muad_agent_core.context.summary import summary_from_payload, summary_message
from muad_agent_core.model.budget import MESSAGE_PROTOCOL_OVERHEAD_BYTES
from muad_agent_core.model.provider import ModelMessage, ModelRole, ModelToolCall, text_of
from muad_logging import get_logger
from pydantic import JsonValue
from sqlalchemy import select, true
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import Artifact, CanonicalEvent
from ..metrics import CONTEXT_COMPACTION_METRIC, record_outcome
from .attachments.inbound import attachments_from_payload, render_attachment_reference
from .attachments.tool_results import TOOL_RESULT_ARTIFACT_TYPE, reference_payload
from .context_events import covered_up_to, latest_summary, protected_event_ids
from .human_input_outcome import human_input_context_note
from .memory_confirmation_outcome import confirmation_context_note

HISTORY_EVENT_TYPES = (
    "USER_MESSAGE",
    "ASSISTANT_MESSAGE",
    "MEMORY_CONFIRMATION_RESOLVED",
    "HUMAN_INPUT_RESOLVED",
    "TOOL_CALL",
    "ASSISTANT_TURN",
    "TOOL_TASK_ACCEPTED",
    "BACKGROUND_RESULT",
    "TOOL_SUBMISSION_FAILED",
)

#: Confirmed terminal facts that may turn an unmatched tool call into an unknown/cancelled fact.
TERMINAL_TOOL_FACT_EVENT_TYPES = ("CANCEL", "RUN_COMPLETED", "RUN_FAILED")

#: keyset 分页的单页事件数：只是查询分块，不是历史上限。
READ_PAGE_SIZE = 20
#: 尾部读取留出的组边界余量。
READ_HEADROOM = 1.25
#: 头部锚点最多保留的组数（首个 user 组 + 其后首个 assistant/tool 组）。
HEAD_ANCHOR_GROUPS = 2

_EVENT_COLUMNS = (
    CanonicalEvent.id,
    CanonicalEvent.tenant_id,
    CanonicalEvent.conversation_id,
    CanonicalEvent.run_id,
    CanonicalEvent.seq,
    CanonicalEvent.event_type,
    CanonicalEvent.payload_json,
    CanonicalEvent.artifact_id,
)


def _select_events() -> sa.Select[Any]:
    return select(*_EVENT_COLUMNS)


def _event_from_mapping(row: Mapping[str, Any]) -> CanonicalEvent:
    return CanonicalEvent(**dict(row))


def _events_from_mappings(rows: Sequence[Mapping[str, Any]]) -> list[CanonicalEvent]:
    return [_event_from_mapping(row) for row in rows]


def _event_mappings(result: Any) -> list[Mapping[str, Any]]:
    return list(result.mappings().all())


@dataclass(frozen=True, slots=True)
class LoadedHistory:
    """History assembly result: messages plus the seq boundaries needed by the request boundary."""

    messages: tuple[ModelMessage, ...] = ()
    covered_seq: int = 0
    material_scan_end_seq: int = 0
    head_end_seq: int | None = None
    earlier_records: int | None = 0


@dataclass(frozen=True, slots=True)
class ActiveSkillContext:
    keys: tuple[str, ...] = ()
    groups: tuple[Group, ...] = ()

    def merge(self, history: Sequence[ModelMessage]) -> tuple[ModelMessage, ...]:
        """Restore complete instruction groups before the request's protected-context plan."""
        if not self.groups:
            return tuple(history)
        prefix, body = split_protected_prefix(history)
        protected = {group[0].source_event_id: group for group in self.groups}
        groups = [protected.pop(group[0].source_event_id, group) for group in split_groups(body)]
        groups.extend(protected.values())
        groups.sort(key=lambda group: group[0].source_event_seq or 0)
        return (*prefix, *(message for group in groups for message in group))


@dataclass(frozen=True, slots=True)
class SkillExchangeEvent:
    """Read-only fields needed for pairing sibling tools and resolving their artifact references."""

    tenant_id: str
    conversation_id: uuid.UUID
    run_id: uuid.UUID
    id: uuid.UUID
    seq: int
    event_type: str
    payload_json: Mapping[str, JsonValue]
    artifact_id: uuid.UUID | None


type _ToolEvent = CanonicalEvent | SkillExchangeEvent


@dataclass(slots=True)
class SkillRecovery:
    """Active instructions and their exchanges for a single checkpoint read."""

    loads: dict[str, tuple[str, str]] = field(default_factory=dict)
    events: tuple[SkillExchangeEvent, ...] = ()
    first_family: str | None = None


class DbBackedContextBuilder:
    def __init__(self, *, session_factory: SessionFactoryProvider) -> None:
        self._session_factory = session_factory

    async def load_skill_context(
        self, *, tenant_id: str, conversation_id: uuid.UUID, run_id: uuid.UUID,
        restoring: Collection[uuid.UUID] = (),
        skills: SkillRecovery | None = None,
    ) -> ActiveSkillContext:
        """Reuse the segment fold and check references after result materialization."""
        events: Sequence[_ToolEvent]
        if skills is not None:
            if not skills.loads:
                return ActiveSkillContext()
            events, loads = skills.events, skills.loads
            if any(
                event.tenant_id != tenant_id or event.conversation_id != conversation_id
                or event.run_id != run_id or event.event_type not in ("ASSISTANT_TURN", "TOOL_CALL")
                for event in events
            ):
                raise ValueError("Skill recovery events do not belong to the requested Run")
        async with self._session_factory()() as session:
            if skills is None:
                rows = await session.execute(
                    _select_events()
                    .where(
                        CanonicalEvent.tenant_id == tenant_id,
                        CanonicalEvent.conversation_id == conversation_id,
                        CanonicalEvent.run_id == run_id,
                        CanonicalEvent.event_type.in_(("ASSISTANT_TURN", "TOOL_CALL")),
                        CanonicalEvent.is_deleted == sa.false(),
                    )
                    .order_by(CanonicalEvent.seq)
                )
                events = _events_from_mappings(_event_mappings(rows))
                loads = active_skill_loads(recovery.fold_events([
                    {"event_type": event.event_type, "payload": event.payload_json}
                    for event in events
                ]))
                if not loads:
                    return ActiveSkillContext()
            references = await self._artifact_references(session, tenant_id, events, restoring)
        return _active_skill_context(events, references, loads)

    async def load_history(
        self, *, tenant_id: str, conversation_id: uuid.UUID, user_id: uuid.UUID | None,
        budget_tokens: int, current_message_id: str | None = None, through_seq: int | None = None,
        unconsumed_run_id: uuid.UUID | None = None, consumed_event_seq: int = 0,
        restoring: Collection[uuid.UUID] = (), read_session: AsyncSession | None = None,
    ) -> LoadedHistory:
        """Read owned canonical history within the token read budget; never trim or write."""
        if isinstance(budget_tokens, bool) or budget_tokens < 1:
            raise ValueError("history budget must be a positive integer")
        source = nullcontext(read_session) if read_session is not None else self._session_factory()()
        async with source as session:
            allowed, summary_row = await latest_summary(session, tenant_id, conversation_id, user_id=user_id)
            if not allowed:
                return LoadedHistory()
            payload = summary_row.payload_json if summary_row is not None else None
            if not isinstance(payload, Mapping):
                payload = None
            summary = summary_from_payload(payload.get("summary")) if payload is not None else None
            if summary_row is not None and summary is None:
                record_outcome(CONTEXT_COMPACTION_METRIC, "FAILED", {"layer": "summary"})
                get_logger(__name__).warning(
                    "context_summary_restore_failed", extra={"conversation_id": str(conversation_id)},
                )
            covered = covered_up_to(payload) if summary is not None else 0
            events, exchange_ids, references, history = await self._read_history_events(
                session, tenant_id, conversation_id, budget_tokens, covered=covered,
                protected=protected_event_ids(payload), current_message_id=current_message_id,
                through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
                consumed_event_seq=consumed_event_seq, restoring=restoring,
            )

        messages: list[ModelMessage] = []
        if summary_row is not None and summary is not None:
            messages.append(replace(
                summary_message(summary), source_event_id=str(summary_row.id),
                source_event_seq=summary_row.seq, origin="SUMMARY",
            ))
        messages.extend(
            replace(message, origin=MessageOrigin.PREVIOUS_EXCHANGE)
            if message.source_event_id in exchange_ids else message
            for _, message in _history_entries(events, _paired_tool_results(events, references))
        )
        return replace(history, messages=tuple(messages))

    async def _read_history_events(
        self, session: AsyncSession, tenant_id: str, conversation_id: uuid.UUID, budget_tokens: int,
        *, covered: int, protected: Sequence[str], current_message_id: str | None,
        through_seq: int | None, unconsumed_run_id: uuid.UUID | None, consumed_event_seq: int,
        restoring: Collection[uuid.UUID],
    ) -> tuple[list[CanonicalEvent], set[str], dict[uuid.UUID, dict[str, JsonValue]], LoadedHistory]:
        tail, reached = await self._read_tail(
            session, tenant_id, conversation_id, budget_tokens, covered=covered,
            through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        material, head_end = await self._read_material(
            session, tenant_id, conversation_id, budget_tokens, covered=covered,
            tail_events=tail, tail_reached_boundary=reached, current_message_id=current_message_id,
            through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        material_end = material[-1].seq if material else 0
        complete = reached and covered == 0
        pinned = await self._read_protected(
            session, tenant_id, conversation_id, protected, through_seq=through_seq,
        )
        # 未消费事件过滤不会排除用户消息。完整历史中不足两条用户消息时没有上一轮。
        has_previous = not complete or sum(e.event_type == "USER_MESSAGE" for e in tail) >= 2
        previous = await self._read_previous_exchange(
            session, tenant_id, conversation_id, current_message_id, through_seq, budget_tokens,
            covered=covered,
        ) if has_previous else []
        exchange_ids = {str(event.id) for event in previous}
        events = await self._attach_terminal_tool_facts(
            session, tenant_id, conversation_id, _merge_events(material, tail, pinned, previous),
            through_seq=through_seq,
        )
        references = await self._artifact_references(session, tenant_id, events, restoring)
        earlier = 0 if complete else await self._earlier_records(
            session, tenant_id, conversation_id, gap_start=max(material_end, head_end or 0),
            tail_start=min((event.seq for event in tail), default=None),
            protected=(*protected, *exchange_ids),
            through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        return events, exchange_ids, references, LoadedHistory(
            covered_seq=covered, material_scan_end_seq=material_end, head_end_seq=head_end,
            earlier_records=earlier,
        )

    @staticmethod
    async def _attach_terminal_tool_facts(
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        events: list[CanonicalEvent],
        *,
        through_seq: int | None,
    ) -> list[CanonicalEvent]:
        """Read cancel/interruption facts only when an assistant turn left a tool call unmatched."""
        paired = _paired_tool_results(events, {})
        incomplete = [
            event
            for event in events
            if event.event_type == "ASSISTANT_TURN"
            and any(
                call.id not in paired.get(event.seq, {})
                for call in _tool_calls((event.payload_json or {}).get("tool_calls"))
            )
        ]
        if not incomplete:
            return events
        minimum_seq = min(event.seq for event in incomplete)
        statement = _select_events().where(
            CanonicalEvent.tenant_id == tenant_id,
            CanonicalEvent.conversation_id == conversation_id,
            ((CanonicalEvent.is_deleted) == sa.false()),
            CanonicalEvent.event_type.in_(TERMINAL_TOOL_FACT_EVENT_TYPES),
            CanonicalEvent.seq > minimum_seq,
            CanonicalEvent.seq <= through_seq if through_seq is not None else true(),
        ).order_by(CanonicalEvent.seq)
        terminal = _events_from_mappings(
            _event_mappings(await session.execute(statement))
        )
        if not terminal:
            return events
        return _merge_events(events, terminal)

    @staticmethod
    async def _read_previous_exchange(
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        current_message_id: str | None,
        through_seq: int | None,
        budget_tokens: int,
        *,
        covered: int = 0,
    ) -> list[CanonicalEvent]:
        if not current_message_id:
            return []
        event = CanonicalEvent
        base_scope = (
            event.tenant_id == tenant_id,
            event.conversation_id == conversation_id,
            ((event.is_deleted) == sa.false()),
            event.seq <= through_seq if through_seq is not None else true(),
        )
        current = select(sa.func.max(event.seq)).where(
            *base_scope,
            event.event_type == "USER_MESSAGE",
            event.payload_json["message_id"].as_string() == current_message_id,
        ).correlate(None).scalar_subquery()
        previous = select(sa.func.max(event.seq)).where(
            *base_scope, event.event_type == "USER_MESSAGE", event.seq < current,
        ).correlate(None).scalar_subquery()
        events = _events_from_mappings(
            _event_mappings(
                await session.execute(
                    _select_events()
                    .where(
                        *base_scope,
                        event.seq >= previous,
                        event.seq < current,
                        event.seq > covered,
                        event.event_type.in_(
                            (
                                "USER_MESSAGE",
                                "ASSISTANT_TURN",
                                "TOOL_CALL",
                                "ASSISTANT_MESSAGE",
                                "TOOL_TASK_ACCEPTED",
                                "BACKGROUND_RESULT",
                                "TOOL_SUBMISSION_FAILED",
                            )
                        ),
                    )
                    .order_by(event.seq)
                )
            )
        )
        if not events:
            return []
        if _estimate_events_tokens(events) <= budget_tokens // 2:
            return events
        # Keep the goal and the final answer when the full exchange cannot fit.
        previous_user = events[0] if events[0].event_type == "USER_MESSAGE" else None
        answer = next(
            (item for item in reversed(events) if item.event_type == "ASSISTANT_MESSAGE"),
            None,
        )
        fallback = [item for item in (previous_user, answer) if item is not None]
        if not fallback or _estimate_events_tokens(fallback[:1]) > budget_tokens // 2:
            return []
        return fallback if _estimate_events_tokens(fallback) <= budget_tokens // 2 else fallback[:1]

    async def _read_tail(
        self,
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        budget_tokens: int,
        *,
        covered: int,
        through_seq: int | None,
        unconsumed_run_id: uuid.UUID | None,
        consumed_event_seq: int,
    ) -> tuple[list[CanonicalEvent], bool]:
        statement = _select_events().where(
            *self._history_conditions(
                tenant_id,
                conversation_id,
                covered=covered,
                through_seq=through_seq,
                unconsumed_run_id=unconsumed_run_id,
                consumed_event_seq=consumed_event_seq,
            )
        ).order_by(CanonicalEvent.seq.desc()).limit(READ_PAGE_SIZE)
        events: list[CanonicalEvent] = []
        estimated = 0
        reached_boundary = True
        while True:
            query = statement.where(CanonicalEvent.seq < events[-1].seq) if events else statement
            page = _events_from_mappings(_event_mappings(await session.execute(query)))
            if not page:
                break
            events.extend(page)
            estimated += _estimate_events_tokens(page)
            if estimated >= budget_tokens * READ_HEADROOM:
                reached_boundary = False
                break
            if len(page) < READ_PAGE_SIZE:
                break
        events.reverse()
        return events, reached_boundary

    async def _read_material(
        self,
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        budget_tokens: int,
        *,
        covered: int,
        tail_events: Sequence[CanonicalEvent],
        tail_reached_boundary: bool,
        current_message_id: str | None,
        through_seq: int | None,
        unconsumed_run_id: uuid.UUID | None,
        consumed_event_seq: int,
    ) -> tuple[list[CanonicalEvent], int | None]:
        if tail_reached_boundary:
            # 锚点限定在原始首屏，过滤当前输入不能把下一页的事件补进来。
            first = [e for e in tail_events[:READ_PAGE_SIZE] if not _is_current_input(e, current_message_id)]
            material = [e for e in tail_events if not _is_current_input(e, current_message_id)]
            return material, None if covered else self._head_end(first, budget_tokens)

        statement = _select_events().where(
            *self._history_conditions(
                tenant_id,
                conversation_id,
                covered=covered,
                through_seq=through_seq,
                unconsumed_run_id=unconsumed_run_id,
                consumed_event_seq=consumed_event_seq,
            )
        ).order_by(CanonicalEvent.seq).limit(READ_PAGE_SIZE)
        material = []
        head_end = None
        estimated = 0
        cursor: int | None = None
        while True:
            query = statement.where(CanonicalEvent.seq > cursor) if cursor is not None else statement
            raw = _events_from_mappings(_event_mappings(await session.execute(query)))
            if not raw:
                break
            # 过滤只影响材料预算和覆盖边界，翻页仍按数据库返回的完整页推进。
            page = [event for event in raw if not _is_current_input(event, current_message_id)]
            if cursor is None and not covered:
                head_end = self._head_end(page, budget_tokens)
            material.extend(page)
            estimated += _estimate_events_tokens(page)
            if estimated >= budget_tokens or len(raw) < READ_PAGE_SIZE:
                break
            cursor = raw[-1].seq
        return material, head_end

    @staticmethod
    def _head_end(rows: Sequence[CanonicalEvent], budget_tokens: int) -> int | None:
        user_index = next(
            (index for index, event in enumerate(rows) if event.event_type == "USER_MESSAGE"),
            None,
        )
        if user_index is None:
            return None
        selected = [rows[user_index]]
        for event in rows[user_index + 1 :]:
            if event.event_type in ("ASSISTANT_TURN", "ASSISTANT_MESSAGE"):
                selected.append(event)
                if event.event_type == "ASSISTANT_TURN":
                    following_index = rows.index(event) + 1
                    for following in rows[following_index:]:
                        if following.event_type != "TOOL_CALL":
                            break
                        selected.append(following)
                break
            if event.event_type == "TOOL_CALL":
                selected.append(event)
                continue
            break
        if len(selected) > 1 and _estimate_events_tokens(selected) > (budget_tokens / 2):
            selected = [rows[user_index]]
        return selected[-1].seq

    async def _read_protected(
        self,
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        protected: Sequence[str],
        *,
        through_seq: int | None,
    ) -> list[CanonicalEvent]:
        if not protected:
            return []
        statement = _select_events().where(
            CanonicalEvent.tenant_id == tenant_id,
            CanonicalEvent.conversation_id == conversation_id,
            CanonicalEvent.id.in_(protected),
            ((CanonicalEvent.is_deleted) == sa.false()),
            CanonicalEvent.seq <= through_seq if through_seq is not None else true(),
        )
        return _events_from_mappings(
            _event_mappings(await session.execute(statement))
        )

    async def _earlier_records(
        self,
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        *,
        gap_start: int,
        tail_start: int | None,
        protected: Sequence[str],
        through_seq: int | None,
        unconsumed_run_id: uuid.UUID | None,
        consumed_event_seq: int,
    ) -> int | None:
        if tail_start is None or tail_start <= gap_start:
            return 0
        conditions = self._history_conditions(
            tenant_id,
            conversation_id,
            covered=gap_start,
            through_seq=through_seq,
            unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        statement = select(sa.func.count()).select_from(CanonicalEvent).where(
            *conditions,
            CanonicalEvent.seq > gap_start,
            CanonicalEvent.seq < tail_start,
            ~CanonicalEvent.id.in_(protected) if protected else true(),
        )
        try:
            return int((await session.scalar(statement)) or 0)
        except SQLAlchemyError as exc:
            get_logger(__name__).warning(
                "context_earlier_records_failed",
                extra={"conversation_id": str(conversation_id), "error_type": type(exc).__name__},
            )
            return None

    @staticmethod
    def _history_conditions(
        tenant_id: str,
        conversation_id: uuid.UUID,
        *,
        covered: int,
        through_seq: int | None,
        unconsumed_run_id: uuid.UUID | None,
        consumed_event_seq: int,
    ) -> tuple[Any, ...]:
        conditions: list[Any] = [
            CanonicalEvent.tenant_id == tenant_id,
            CanonicalEvent.conversation_id == conversation_id,
            CanonicalEvent.event_type.in_(HISTORY_EVENT_TYPES),
            ((CanonicalEvent.is_deleted) == sa.false()),
            CanonicalEvent.seq > covered,
            CanonicalEvent.seq <= through_seq if through_seq is not None else true(),
        ]
        if unconsumed_run_id is not None:
            conditions.append(
                ~(
                    (CanonicalEvent.run_id == unconsumed_run_id)
                    & CanonicalEvent.event_type.in_(
                        ("TOOL_TASK_ACCEPTED", "BACKGROUND_RESULT", "TOOL_SUBMISSION_FAILED")
                    )
                    & (CanonicalEvent.seq > consumed_event_seq)
                )
            )
        return tuple(conditions)

    async def _artifact_references(
        self, session: AsyncSession, tenant_id: str, events: Sequence[_ToolEvent],
        restoring: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, dict[str, JsonValue]]:
        """同一批查询恢复直接引用和长等待后按来源事件外置的结果（含同轮工具）。"""
        ids = {event.artifact_id for event in events if event.artifact_id}
        local_runs = {
            event.run_id for event in events
            if event.event_type == "TOOL_CALL" and event.id not in restoring
            and (event.payload_json or {}).get("local_skill")
        }
        delayed = {
            (event.run_id, str(event.id)): event.id for event in events
            if event.run_id in local_runs and event.event_type == "TOOL_CALL"
            and not event.artifact_id and event.id not in restoring
        }
        if not ids and not delayed:
            return {}
        source = Artifact.metadata_json["source_event_id"].astext
        match: sa.ColumnElement[bool] = Artifact.id.in_(ids)
        if delayed:
            match = sa.or_(match, sa.and_(
                Artifact.run_id.in_(local_runs),
                Artifact.artifact_type == TOOL_RESULT_ARTIFACT_TYPE,
                source.in_([key for _, key in delayed]),
            ))
        rows = await session.execute(
            select(Artifact.id, Artifact.size, Artifact.checksum, Artifact.preview_text,
                   Artifact.run_id, source.label("source"), Artifact.artifact_type)
            .where(Artifact.tenant_id == tenant_id, Artifact.is_deleted.is_(False), match)
        )
        references: dict[uuid.UUID, dict[str, JsonValue]] = {}
        for row in rows:
            ref: dict[str, JsonValue] = {
                "artifact_id": str(row.id), "size": row.size, "checksum": row.checksum,
                "preview": row.preview_text or "",
            }
            if row.id in ids:
                references[row.id] = ref
            event_id = delayed.get((row.run_id, row.source))
            if event_id and row.artifact_type == TOOL_RESULT_ARTIFACT_TYPE:
                references[event_id] = ref
        return references


def _is_current_input(event: CanonicalEvent, current_message_id: str | None) -> bool:
    if current_message_id is None:
        return False
    payload = event.payload_json or {}
    return payload.get("message_id") == current_message_id


def _estimate_events_tokens(events: Sequence[CanonicalEvent]) -> int:
    return sum(
        len(json.dumps(event.payload_json or {}, ensure_ascii=False).encode("utf-8"))
        + MESSAGE_PROTOCOL_OVERHEAD_BYTES
        for event in events
    )


def _merge_events(*groups: Sequence[CanonicalEvent]) -> list[CanonicalEvent]:
    unique: dict[uuid.UUID, CanonicalEvent] = {}
    for events in groups:
        for event in events:
            unique[event.id] = event
    return sorted(unique.values(), key=lambda event: event.seq)


def active_skill_loads(fold: recovery.RecoveryFold) -> dict[str, tuple[str, str]]:
    latest: dict[str, tuple[str, str]] = {}
    for call in fold.calls:
        key = call.declaration.arguments.get("skill_key")
        if (call.declaration.tool_name == "load_skill" and isinstance(key, str) and key
                and call.completed is not None and call.completed.status == "OK"):
            latest[key] = call.declaration.call_id, call.completed.content
    return latest


def _active_skill_context(
    events: Sequence[_ToolEvent], references: Mapping[uuid.UUID, dict[str, JsonValue]],
    latest: Mapping[str, tuple[str, str]],
) -> ActiveSkillContext:
    contents = dict(latest.values())
    results = _paired_tool_results(events, references)
    for turn_results in results.values():
        for call_id, message in turn_results.items():
            if call_id in contents:
                turn_results[call_id] = replace(message, content=contents[call_id])
    groups = tuple(
        _tool_exchange(event, results.get(event.seq, {}))
        for event in events
        if event.event_type == "ASSISTANT_TURN" and any(
            call.id in contents for call in _tool_calls((event.payload_json or {}).get("tool_calls"))
        )
    )
    return ActiveSkillContext(tuple(latest), tuple(group for group in groups if group))


def _terminal_tool_fact(
    events: Sequence[_ToolEvent], turn: _ToolEvent
) -> tuple[str, _ToolEvent] | None:
    """Confirmed terminal fact after an assistant turn: user cancel or execution interruption."""
    for event in events:
        if event.seq <= turn.seq or event.run_id != turn.run_id:
            continue
        if event.event_type == "CANCEL":
            return "cancelled", event
        if event.event_type == "RUN_FAILED":
            return "interrupted", event
        if event.event_type == "RUN_COMPLETED":
            status = (event.payload_json or {}).get("status")
            if status == "CANCELLED":
                return "cancelled", event
            if status == "FAILED":
                return "interrupted", event
            if status in ("COMPLETED", "SUCCEEDED"):
                return None
    return None


def _synthetic_tool_content(kind: str) -> str:
    if kind == "cancelled":
        return (
            "[工具调用未完成：结果未知（用户已取消）；"
            "用户已停止，未再次明确要求不得自动恢复全量执行。]"
        )
    return (
        "[工具调用未完成：结果未知（执行中断）；"
        "未确认的外部副作用保持未知，不要自动恢复全量执行。]"
    )


def _is_pending_review_result(payload: Mapping[str, JsonValue]) -> bool:
    """判定 TOOL_CALL 是否为"待人工审批未执行"的**合成**结果（非真实执行）。"""
    outcome = payload.get("outcome")
    return isinstance(outcome, Mapping) and outcome.get("error_code") == COMMAND_REVIEW_PENDING_CODE


def _paired_tool_results(
    events: Sequence[_ToolEvent], references: Mapping[uuid.UUID, dict[str, JsonValue]]
) -> dict[int, dict[str, ModelMessage]]:
    """按 Run 与声明轮次配对；跨轮可复用调用 ID，孤儿和重复结果不回放。

    Unmatched calls only get a synthetic unknown TOOL message when a later
    CANCEL/RUN_FAILED fact confirms the turn was cancelled/interrupted.
    """
    pending: dict[tuple[uuid.UUID | None, str], int] = {}
    results: dict[int, dict[str, ModelMessage]] = {}
    declared: dict[int, tuple[_ToolEvent, tuple[ModelToolCall, ...]]] = {}
    synthetic: dict[tuple[int, str], bool] = {}
    for event in events:
        payload = event.payload_json or {}
        if event.event_type == "ASSISTANT_TURN":
            calls = _tool_calls(payload.get("tool_calls"))
            if calls:
                declared[event.seq] = (event, calls)
            for call in calls:
                pending[event.run_id, call.id] = event.seq
        elif event.event_type == "TOOL_CALL":
            call_id = payload.get("tool_call_id")
            if not isinstance(call_id, str):
                continue
            turn_seq = pending.get((event.run_id, call_id))
            if turn_seq is None:
                continue
            is_synthetic = _is_pending_review_result(payload)
            key = (turn_seq, call_id)
            if key in synthetic:
                if not synthetic[key]:
                    continue  # 已存真实结果：保留首条，忽略后续重复
                if is_synthetic:
                    continue  # 已存合成结果：保留首条合成
                # 真实结果覆盖此前的合成结果（放行覆盖）
            artifact_ref = references.get(event.artifact_id or event.id)
            results.setdefault(turn_seq, {})[call_id] = ModelMessage(
                role=ModelRole.TOOL,
                content=_tool_message_content(payload, artifact_ref),
                tool_call_id=call_id,
                source_event_id=str(event.id),
                source_event_seq=event.seq,
                origin="TOOL",
            )
            synthetic[key] = is_synthetic
    _fill_interrupted_calls(events, declared, results)
    return results


def _fill_interrupted_calls(
    events: Sequence[_ToolEvent],
    declared: Mapping[int, tuple[_ToolEvent, tuple[ModelToolCall, ...]]],
    results: dict[int, dict[str, ModelMessage]],
) -> None:
    for turn_seq, (turn, calls) in declared.items():
        missing = [call for call in calls if call.id not in results.get(turn_seq, {})]
        if not missing:
            continue
        fact = _terminal_tool_fact(events, turn)
        if fact is None:
            continue
        kind, terminal = fact
        content = _synthetic_tool_content(kind)
        for call in missing:
            results.setdefault(turn_seq, {})[call.id] = ModelMessage(
                role=ModelRole.TOOL,
                content=content,
                tool_call_id=call.id,
                source_event_id=str(terminal.id),
                source_event_seq=terminal.seq,
                origin="TOOL",
            )


def _history_entries(
    events: list[CanonicalEvent], results: Mapping[int, dict[str, ModelMessage]]
) -> list[tuple[int, ModelMessage]]:
    entries: list[tuple[int, ModelMessage]] = []
    round_no = 0
    for event in events:
        if event.event_type == "ASSISTANT_TURN":
            exchange = _tool_exchange(event, results.get(event.seq, {}))
            if exchange:
                round_no += 1
                entries.extend((round_no, message) for message in exchange)
        elif event.event_type == "MEMORY_CONFIRMATION_RESOLVED":
            note = confirmation_context_note(event.payload_json or {})
            if note is not None:
                _append_confirmation(entries, note)
        elif event.event_type == "HUMAN_INPUT_RESOLVED":
            note = human_input_context_note(event.payload_json or {})
            if note is not None:
                _append_confirmation(entries, note)
        else:
            message = _ordinary_message(event)
            if message is not None:
                entries.append((0, message))
    return entries


def _tool_exchange(
    event: _ToolEvent, results: Mapping[str, ModelMessage]
) -> tuple[ModelMessage, ...]:
    """完整结果紧跟声明展开，交错的入站/确认事件不能拆开工具往返。"""
    payload = event.payload_json or {}
    calls = tuple(call for call in _tool_calls(payload.get("tool_calls")) if call.id in results)
    if not calls:
        return ()
    reasoning = payload.get("reasoning_content")
    assistant = ModelMessage(
        role=ModelRole.ASSISTANT,
        content=str(payload.get("text") or ""),
        tool_calls=calls,
        reasoning_content=reasoning if isinstance(reasoning, str) and reasoning else None,
        source_event_id=str(event.id),
        source_event_seq=event.seq,
        origin="ASSISTANT",
    )
    return (assistant, *(results[call.id] for call in calls))


def _ordinary_message(event: CanonicalEvent) -> ModelMessage | None:
    payload = event.payload_json or {}
    if event.event_type == "USER_MESSAGE":
        # 历史附件保留文本引用；模型需要正文时通过附件工具按需读取。
        reference = render_attachment_reference(attachments_from_payload(payload.get("attachments")))
        text = str(payload.get("text", ""))
        message_id = payload.get("message_id")
        return ModelMessage(
            role=ModelRole.USER,
            content="\n".join(part for part in (text, reference) if part),
            message_id=message_id if isinstance(message_id, str) and message_id else str(event.id),
            source_event_id=str(event.id),
            source_event_seq=event.seq,
            origin="USER_INPUT",
        )
    if event.event_type == "ASSISTANT_MESSAGE":
        return ModelMessage(
            role=ModelRole.ASSISTANT,
            content=str(payload.get("text", "")),
            source_event_id=str(event.id),
            source_event_seq=event.seq,
            origin="ASSISTANT",
        )
    if event.event_type in ("TOOL_TASK_ACCEPTED", "BACKGROUND_RESULT", "TOOL_SUBMISSION_FAILED"):
        from .async_tools.materialization import external_data

        return ModelMessage(
            role=ModelRole.USER,
            content=external_data(event.event_type, payload),
            source_event_id=str(event.id),
            source_event_seq=event.seq,
            origin="BACKGROUND_RESULT",
        )
    return None


def _append_confirmation(
    entries: list[tuple[int, ModelMessage]], note: str
) -> None:
    """确认是引用事实，紧邻真实用户消息时合并，使请求仍以 user 结尾。"""
    if (
        entries
        and entries[-1][0] == 0
        and entries[-1][1].role is ModelRole.USER
    ):
        content = text_of(entries[-1][1].content)
        entries[-1] = (
            0,
            replace(entries[-1][1], content=f"{content}\n{note}" if content else note),
        )
    else:
        entries.append((0, ModelMessage(role=ModelRole.USER, content=note)))


def _tool_calls(raw: JsonValue) -> tuple[ModelToolCall, ...]:
    """把事件里的 tool_calls JSON 还原成契约对象；脏项跳过，不让一条坏数据崩掉整段历史。"""
    if not isinstance(raw, list):
        return ()
    calls: list[ModelToolCall] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        call_id, name = item.get("id"), item.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str) or call_id in seen:
            continue
        seen.add(call_id)
        arguments = item.get("arguments")
        calls.append(
            ModelToolCall(
                id=call_id,
                name=name,
                arguments=dict(arguments) if isinstance(arguments, dict) else {},
            )
        )
    return tuple(calls)


def _tool_message_content(payload: Mapping[str, JsonValue], artifact_ref: dict[str, JsonValue] | None) -> str:
    """TOOL 消息的正文：外置过 ⇒ 当时那条引用 JSON；没外置 ⇒ 落库的有界预览；都没有才回落工具名。"""
    if artifact_ref is not None:
        return reference_payload(artifact_ref)
    preview = payload.get("preview")
    if isinstance(preview, str) and preview:
        return preview
    return f"[tool:{payload.get('tool_name')}]"


__all__ = [
    "ActiveSkillContext",
    "DbBackedContextBuilder",
    "HISTORY_EVENT_TYPES",
    "LoadedHistory",
    "SkillExchangeEvent",
    "SkillRecovery",
    "active_skill_loads",
]
