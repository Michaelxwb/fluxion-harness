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
from muad_agent_core.context.compactor import Group, split_groups, split_protected_prefix
from muad_agent_core.context.plan import MessageOrigin
from muad_agent_core.context.summary import summary_from_payload, summary_message
from muad_agent_core.model.budget import MESSAGE_PROTOCOL_OVERHEAD_BYTES
from muad_agent_core.model.provider import ModelMessage, ModelRole, ModelToolCall, text_of
from muad_agent_core.tools.result import redact_tool_diagnostics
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
from .run_events import FAILURE_RECEIPT_KEY

INTERRUPTION_EVENTS = ("CANCEL", "RUN_FAILED")
HISTORY_EVENT_TYPES = (
    "USER_MESSAGE",
    "ASSISTANT_MESSAGE",
    "MEMORY_CONFIRMATION_RESOLVED",
    "HUMAN_INPUT_RESOLVED",
    "TOOL_CALL",
    "TOOL_CALL_STARTED",
    "ASSISTANT_TURN",
    "TOOL_TASK_ACCEPTED",
    "BACKGROUND_RESULT",
    "TOOL_SUBMISSION_FAILED",
    *INTERRUPTION_EVENTS,
)
_EXCHANGE_EVENT_TYPES = tuple(
    kind for kind in HISTORY_EVENT_TYPES
    if kind not in ("MEMORY_CONFIRMATION_RESOLVED", "HUMAN_INPUT_RESOLVED")
)

#: Confirmed terminal facts that may turn an unmatched tool call into an unknown/cancelled fact.
TERMINAL_TOOL_FACT_EVENT_TYPES = (*INTERRUPTION_EVENTS, "RUN_COMPLETED")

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
    # Failure receipts duplicate the user-visible answer and carry a potentially large
    # diagnostic. Only the answer identifies the delivery copy to omit from model history.
    sa.case(
        (CanonicalEvent.event_type == "RUN_FAILED",
         sa.func.jsonb_build_object("final_text", CanonicalEvent.payload_json["final_text"].astext)),
        else_=CanonicalEvent.payload_json,
    ).label("payload_json"),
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


def _failure_receipt(event: CanonicalEvent) -> bool:
    return (
        event.event_type == "ASSISTANT_MESSAGE"
        and (event.payload_json or {}).get(FAILURE_RECEIPT_KEY) is True
    )


def _interruption(event: CanonicalEvent) -> bool:
    return event.event_type in INTERRUPTION_EVENTS or _failure_receipt(event)


@dataclass(frozen=True, slots=True)
class LoadedHistory:
    """History assembly result: messages plus the seq boundaries needed by the request boundary."""

    messages: tuple[ModelMessage, ...] = ()
    covered_seq: int = 0
    material_scan_end_seq: int = 0
    head_end_seq: int | None = None
    earlier_records: int | None = 0
    has_inbound_attachments: bool = False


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


@dataclass(slots=True)
class _HistoryBudget:
    """One immutable conversation read. A row may contribute to several budgets."""

    tokens: int
    _costs: dict[int, int] = field(default_factory=dict)

    def estimate(self, events: Sequence[CanonicalEvent]) -> int:
        total = 0
        for event in events:
            seq = event.seq
            if seq not in self._costs:
                self._costs[seq] = _event_tokens(event)
            total += self._costs[seq]
        return total

    def fit_exchange(self, events: list[CanonicalEvent]) -> list[CanonicalEvent]:
        limit = self.tokens // 2
        if not events or self.estimate(events) <= limit:
            return events
        # Keep the goal and the final answer when the full exchange cannot fit.
        previous_user = events[0] if events[0].event_type == "USER_MESSAGE" else None
        answer = next(
            (item for item in reversed(events) if item.event_type == "ASSISTANT_MESSAGE"),
            None,
        )
        fallback = [item for item in (previous_user, answer) if item is not None]
        if not fallback or self.estimate(fallback[:1]) > limit:
            return []
        selected = fallback if self.estimate(fallback) <= limit else fallback[:1]
        return _merge_events(selected, [event for event in events if _interruption(event)])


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
                or event.run_id != run_id
                or event.event_type not in ("ASSISTANT_TURN", "TOOL_CALL", "TOOL_CALL_STARTED")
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
                        CanonicalEvent.event_type.in_(("ASSISTANT_TURN", "TOOL_CALL", "TOOL_CALL_STARTED")),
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
            allowed, summary_row = await latest_summary(
                session, tenant_id, conversation_id, user_id=user_id, through_seq=through_seq,
            )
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
            events, exchange_ids, paired, history = await self._read_history_events(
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
            for _, message in _history_entries(events, paired)
        )
        has_uploads = any(
            event.event_type == "USER_MESSAGE" and (event.payload_json or {}).get("attachments")
            for event in events
        )
        return replace(history, messages=tuple(messages), has_inbound_attachments=has_uploads)

    async def _read_history_events(
        self, session: AsyncSession, tenant_id: str, conversation_id: uuid.UUID, budget_tokens: int,
        *, covered: int, protected: Sequence[str], current_message_id: str | None,
        through_seq: int | None, unconsumed_run_id: uuid.UUID | None, consumed_event_seq: int,
        restoring: Collection[uuid.UUID],
    ) -> tuple[list[CanonicalEvent], set[str], dict[int, dict[str, ModelMessage]], LoadedHistory]:
        budget = _HistoryBudget(budget_tokens)
        tail, reached = await self._read_tail(
            session, tenant_id, conversation_id, budget, covered=covered,
            through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        complete = reached and covered == 0
        if complete and not tail and not protected:
            return [], set(), {}, LoadedHistory()
        material, head_end = await self._read_material(
            session, tenant_id, conversation_id, budget, covered=covered,
            tail_events=tail, tail_reached_boundary=reached, current_message_id=current_message_id,
            through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        material_end = material[-1].seq if material else 0
        pinned = await self._read_protected(session, tenant_id, conversation_id, protected, through_seq)
        previous = _previous_from_tail(
            tail, current_message_id, complete, consumed_event_seq if unconsumed_run_id else None,
        )
        if previous is None:
            previous = await self._read_previous_exchange(
                session, tenant_id, conversation_id, current_message_id, through_seq, covered=covered,
            )
        previous = budget.fit_exchange(previous)
        exchange_ids = {str(event.id) for event in previous}
        events = _merge_events(material, tail, pinned, previous)
        references = await self._artifact_references(session, tenant_id, events, restoring)
        paired = _paired_tool_results(events, references)
        earlier = 0 if complete else await self._earlier_records(
            session, tenant_id, conversation_id, gap_start=max(material_end, head_end or 0),
            tail_start=tail[0].seq if tail else None,
            protected=(*protected, *exchange_ids),
            through_seq=through_seq, unconsumed_run_id=unconsumed_run_id,
            consumed_event_seq=consumed_event_seq,
        )
        events = await self._attach_terminal_facts(
            session, tenant_id, conversation_id, events, paired, through_seq,
            gap_end=tail[0].seq - 1 if tail and earlier != 0 else covered,
        )
        return events, exchange_ids, paired, LoadedHistory(
            covered_seq=covered, material_scan_end_seq=material_end, head_end_seq=head_end,
            earlier_records=earlier,
        )

    @staticmethod
    async def _attach_terminal_facts(
        session: AsyncSession, tenant_id: str, conversation_id: uuid.UUID,
        events: list[CanonicalEvent], paired: dict[int, dict[str, ModelMessage]],
        through_seq: int | None, *, gap_end: int,
    ) -> list[CanonicalEvent]:
        """Read missing terminal facts once for incomplete tools, retained anchors and summary pins."""
        missing: dict[int, tuple[CanonicalEvent, tuple[ModelToolCall, ...]]] = {}
        for event in events:
            if event.event_type != "ASSISTANT_TURN":
                continue
            results = paired.get(event.seq, {})
            calls = _tool_calls((event.payload_json or {}).get("tool_calls"))
            pending = tuple(call for call in calls if call.id not in results)
            if pending:
                missing[event.seq] = (event, pending)
        if not missing and not gap_end:
            return events
        terminal = [event for event in events if event.event_type in TERMINAL_TOOL_FACT_EVENT_TYPES]
        turns = [turn for turn, _ in missing.values() if _terminal_tool_fact(terminal, turn) is None]
        known = {event.run_id for event in events if _interruption(event)}
        exposed = [
            event for event in events if event.seq < gap_end and event.run_id not in known
            and event.run_id is not None and event.event_type in ("USER_MESSAGE", "ASSISTANT_MESSAGE")
        ]
        if candidates := turns + exposed:
            kinds = TERMINAL_TOOL_FACT_EVENT_TYPES if turns else INTERRUPTION_EVENTS
            statement = _select_events().where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.is_deleted == sa.false(),
                CanonicalEvent.run_id.in_({event.run_id for event in candidates}),
                sa.or_(
                    CanonicalEvent.event_type.in_(kinds),
                    sa.and_(CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
                            CanonicalEvent.payload_json.contains({FAILURE_RECEIPT_KEY: True})),
                ),
                CanonicalEvent.seq > min(event.seq for event in candidates),
                CanonicalEvent.seq <= through_seq if through_seq is not None else true(),
            ).order_by(CanonicalEvent.seq)
            rows = _events_from_mappings(_event_mappings(await session.execute(statement)))
            terminal = _merge_events(terminal, rows)
            events = _merge_events(events, rows)
        _fill_interrupted_calls(terminal, missing, paired)
        return events

    @staticmethod
    async def _read_previous_exchange(
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        current_message_id: str | None,
        through_seq: int | None,
        *,
        covered: int,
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
        statement = _select_events().where(
            *base_scope,
            event.seq >= previous,
            event.seq < current,
            event.seq > covered,
            event.event_type.in_(_EXCHANGE_EVENT_TYPES),
        ).order_by(event.seq)
        return _events_from_mappings(_event_mappings(await session.execute(statement)))

    async def _read_tail(
        self,
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        budget: _HistoryBudget,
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
            estimated += budget.estimate(page)
            if estimated >= budget.tokens * READ_HEADROOM:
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
        budget: _HistoryBudget,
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
            return material, None if covered else self._head_end(first, budget)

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
                head_end = self._head_end(page, budget)
            material.extend(page)
            estimated += budget.estimate(page)
            if estimated >= budget.tokens or len(raw) < READ_PAGE_SIZE:
                break
            cursor = raw[-1].seq
        return material, head_end

    @staticmethod
    def _head_end(rows: Sequence[CanonicalEvent], budget: _HistoryBudget) -> int | None:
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
                        if following.event_type not in ("TOOL_CALL", "TOOL_CALL_STARTED"):
                            break
                        selected.append(following)
                break
            if event.event_type == "TOOL_CALL":
                selected.append(event)
                continue
            break
        if len(selected) > 1 and budget.estimate(selected) > (budget.tokens / 2):
            selected = [rows[user_index]]
        return selected[-1].seq

    async def _read_protected(
        self,
        session: AsyncSession,
        tenant_id: str,
        conversation_id: uuid.UUID,
        protected: Sequence[str],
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


def _event_tokens(event: CanonicalEvent) -> int:
    if event.event_type in INTERRUPTION_EVENTS:
        return 0  # Control facts only change projection of an existing message.
    payload = json.dumps(event.payload_json or {}, ensure_ascii=False).encode("utf-8")
    return len(payload) + MESSAGE_PROTOCOL_OVERHEAD_BYTES


def _previous_from_tail(
    tail: Sequence[CanonicalEvent], current_message_id: str | None,
    complete: bool, filtered_after: int | None,
) -> list[CanonicalEvent] | None:
    """None requests the original scoped query when the tail cannot prove the whole exchange."""
    if not current_message_id:
        return []
    end: int | None = None
    for index in range(len(tail) - 1, -1, -1):
        event = tail[index]
        if event.event_type != "USER_MESSAGE":
            continue
        if end is None:
            message_id = (event.payload_json or {}).get("message_id")
            if message_id is not None and not isinstance(message_id, str):
                return None  # Leave JSON scalar-to-text conversion to the scoped query.
            if message_id == current_message_id:
                end = index
            continue
        # The exchange query includes background facts the tail can filter out.
        current = tail[end].seq
        if filtered_after is not None and current > filtered_after + 1 and current - event.seq != end - index:
            return None
        return [row for row in tail[index:end] if row.event_type in _EXCHANGE_EVENT_TYPES]
    return [] if complete else None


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
            "[运行状态已确认：用户已取消本次运行（CANCELLED）。"
            "工具调用未完成，仅此工具调用的结果未知，不能推断外部操作是否生效。"
            "查询状态时明确回答运行已取消，不得重跑。用户已停止，未再次明确要求不得自动恢复执行。]"
        )
    return (
        "[工具调用未完成：结果未知（执行中断）；"
        "未确认的外部副作用保持未知，不要自动恢复全量执行。]"
    )


def _paired_tool_results(
    events: Sequence[_ToolEvent], references: Mapping[uuid.UUID, dict[str, JsonValue]]
) -> dict[int, dict[str, ModelMessage]]:
    """按 Run 与声明轮次配对；跨轮可复用调用 ID，孤儿和重复结果不回放。

    Terminal facts are added separately for incomplete calls in history.
    """
    pending: dict[tuple[uuid.UUID | None, str], int] = {}
    results: dict[int, dict[str, ModelMessage]] = {}
    synthetic: dict[tuple[int, str], bool] = {}
    started: set[tuple[int, str]] = set()
    for event in events:
        payload = event.payload_json or {}
        if event.event_type == "ASSISTANT_TURN":
            calls = _tool_calls(payload.get("tool_calls"))
            for call in calls:
                pending[event.run_id, call.id] = event.seq
        elif event.event_type in ("TOOL_CALL", "TOOL_CALL_STARTED"):
            call_id = payload.get("tool_call_id")
            if not isinstance(call_id, str):
                continue
            turn_seq = pending.get((event.run_id, call_id))
            if turn_seq is None:
                continue
            key = (turn_seq, call_id)
            if event.event_type == "TOOL_CALL_STARTED" or payload.get("state") == "STARTED":
                started.add(key)
                synthetic.pop(key, None)
                results.get(turn_seq, {}).pop(call_id, None)
                continue
            is_synthetic = recovery.synthetic_result(payload)
            if synthetic.get(key) is False or is_synthetic and (key in started or key in synthetic):
                continue
            artifact_ref = references.get(event.artifact_id or event.id)
            results.setdefault(turn_seq, {})[call_id] = ModelMessage(
                role=ModelRole.TOOL,
                content=redact_tool_diagnostics(_tool_message_content(payload, artifact_ref)),
                tool_call_id=call_id,
                source_event_id=str(event.id),
                source_event_seq=event.seq,
                origin="TOOL",
            )
            synthetic[key] = is_synthetic
    return results


def _fill_interrupted_calls(
    events: Sequence[_ToolEvent],
    missing: Mapping[int, tuple[CanonicalEvent, tuple[ModelToolCall, ...]]],
    results: dict[int, dict[str, ModelMessage]],
) -> None:
    for turn_seq, (turn, calls) in missing.items():
        fact = _terminal_tool_fact(events, turn)
        if fact is None:
            continue
        kind, terminal = fact
        content = _synthetic_tool_content(kind)
        for call in calls:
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
    interrupted = {
        event.run_id: event for event in events
        if event.run_id is not None and _interruption(event)
    }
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
            terminal = interrupted.get(event.run_id) if event.run_id is not None else None
            message = _ordinary_message(event, terminal if terminal and terminal.seq > event.seq else None)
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


def _ordinary_message(event: CanonicalEvent, terminal: CanonicalEvent | None) -> ModelMessage | None:
    payload = event.payload_json or {}
    if event.event_type == "USER_MESSAGE":
        message_id = payload.get("message_id")
        return ModelMessage(
            role=ModelRole.USER,
            content=_history_input(payload, terminal),
            message_id=message_id if isinstance(message_id, str) and message_id else str(event.id),
            source_event_id=str(event.id),
            source_event_seq=event.seq,
            origin="USER_INPUT",
        )
    if event.event_type == "ASSISTANT_MESSAGE":
        if _failure_receipt(event) or (terminal is not None and terminal.event_type == "RUN_FAILED"
                and (terminal.payload_json or {}).get("final_text") == payload.get("text")):
            # This is the delivery copy of the failure receipt, not an assistant turn.
            return None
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


def _history_input(payload: Mapping[str, JsonValue], terminal: CanonicalEvent | None) -> str:
    """Keep the outcome with its input so trimming cannot leave a live cancelled instruction."""
    if terminal is not None and terminal.event_type == "CANCEL":
        return (
            "[Confirmed run status: CANCELLED by the user. For a status question, report that the run "
            "was cancelled without rerunning it. Do not resume automatically.]"
        )
    reference = render_attachment_reference(attachments_from_payload(payload.get("attachments")))
    text = str(payload.get("text", ""))
    content = "\n".join(part for part in (text, reference) if part)
    if terminal is not None:
        return f"{content}\n[This request failed. Do not retry it automatically or infer successful actions.]"
    return content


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
                provider_id=original if isinstance(original := item.get("provider_id"), str) else None,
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
