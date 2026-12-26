"""A single immutable reply language per interactive submission."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from muad_agent_core.memory.language import explicit_reply_locale
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.i18n import SUPPORTED_LOCALES
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.runtime import CanonicalEvent, RunInterrupt, RunRecord, RunSubmission
from .human_input_parser import options_of
from .human_input_resolution import HUMAN_INPUT_RESOLVED
from .run_events import EventWriter
from .run_submission import SUBMISSION_OPEN
from .tool_result_receipts import lock_run_source

REPLY_LOCALE_RESOLVED = "REPLY_LOCALE_RESOLVED"
REPLY_LOCALE_STREAM_TYPE = "run.reply_locale"


def _source_id(submission_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"muad:reply-locale:{submission_id}")


def _locale_query(run: RunRecord, submission_id: uuid.UUID) -> sa.Select[tuple[str]]:
    return sa.select(CanonicalEvent.payload_json["reply_locale"].astext).where(
        CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.source_event_id == _source_id(submission_id),
        CanonicalEvent.conversation_id == run.conversation_id,
        CanonicalEvent.run_id == run.id,
        CanonicalEvent.submission_id == submission_id,
        CanonicalEvent.event_type == REPLY_LOCALE_RESOLVED,
        CanonicalEvent.stream_type == REPLY_LOCALE_STREAM_TYPE,
        CanonicalEvent.is_deleted == sa.false(),
    )


def _checked_locale(value: str | None) -> str | None:
    if value is not None and value not in SUPPORTED_LOCALES:
        raise AppError(ErrorCode.RUN_EVENT_PERSISTENCE_FAILED, data={"event_type": REPLY_LOCALE_RESOLVED})
    return value


async def read_reply_locale(
    session: AsyncSession, run: RunRecord, submission_id: uuid.UUID | None
) -> str | None:
    """Read a committed decision, including for closed submissions and maintenance."""
    if submission_id is None:
        return None
    return _checked_locale(await session.scalar(_locale_query(run, submission_id)))


async def submission_language_request(
    session: AsyncSession, run: RunRecord, submission_id: uuid.UUID | None
) -> str | None:
    """Only the original message for this submission can request a language.

    The Run input can belong to an earlier turn. The answer fact points at
    the matching interrupt, whose frozen labels may themselves look like commands.
    """
    if submission_id is None:
        return None
    event = CanonicalEvent
    rows = await session.execute(
        sa.select(event.event_type, event.payload_json["text"].astext, RunInterrupt.options_json)
        .outerjoin(RunInterrupt, sa.and_(
            event.event_type == HUMAN_INPUT_RESOLVED,
            RunInterrupt.id == event.source_event_id,
            RunInterrupt.tenant_id == event.tenant_id,
            RunInterrupt.run_id == event.run_id,
            RunInterrupt.conversation_id == event.conversation_id,
        ))
        .where(
            event.tenant_id == run.tenant_id,
            event.conversation_id == run.conversation_id,
            event.run_id == run.id,
            event.submission_id == submission_id,
            event.event_type.in_(("USER_MESSAGE", HUMAN_INPUT_RESOLVED)),
            event.is_deleted.is_(False),
        )
    )
    text = ""
    labels: list[str] = []
    for kind, value, options in rows:
        if kind == "USER_MESSAGE":
            text = value or ""
        else:
            labels.extend(option.label for option in options_of(options))
    return explicit_reply_locale(text, option_labels=tuple(labels))


async def freeze_reply_locale(
    session: AsyncSession, run: RunRecord, submission_id: uuid.UUID, locale: str | None
) -> str | None:
    """Caller owns the transaction and wakes the internal stream only after commit."""
    from .async_tools.continuation_service import ExecutionIdentity, ExecutionLeaseLost, ensure_execution

    # Capture the original fence before lock_run_source refreshes any attached ORM row.
    identity = ExecutionIdentity.of(run)
    conversation_id = run.conversation_id
    locked, _ = await lock_run_source(session, identity.tenant_id, run, with_continuation=False)
    # Read after acquiring both locks so a concurrent winner is visible under READ COMMITTED.
    # The statement clock is also the lease check time, after any lock wait.
    decision = await session.execute(
        sa.select(sa.func.statement_timestamp(), _locale_query(locked, submission_id).scalar_subquery())
        .where(
            RunSubmission.id == submission_id,
            RunSubmission.tenant_id == identity.tenant_id,
            RunSubmission.conversation_id == conversation_id,
            RunSubmission.run_id == identity.run_id,
            RunSubmission.actor_user_id == locked.user_id,
            RunSubmission.status == SUBMISSION_OPEN,
            RunSubmission.is_deleted.is_(False),
        )
    )
    row = decision.one_or_none()
    if row is None or locked.conversation_id != conversation_id:
        raise ExecutionLeaseLost("reply locale does not belong to the active submission")
    now, saved = row
    ensure_execution(locked, identity, now)
    if saved is not None:
        return _checked_locale(saved)
    locale = await submission_language_request(session, run, submission_id) or locale
    if locale not in SUPPORTED_LOCALES:
        return None
    await EventWriter(session).append(
        tenant_id=identity.tenant_id,
        conversation_id=conversation_id,
        run_id=identity.run_id,
        submission_id=submission_id,
        source_event_id=_source_id(submission_id),
        event_type=REPLY_LOCALE_RESOLVED,
        stream_type=REPLY_LOCALE_STREAM_TYPE,
        payload={"reply_locale": locale},
    )
    return locale
