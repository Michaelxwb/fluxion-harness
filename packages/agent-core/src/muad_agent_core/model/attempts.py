"""One identity per physical model attempt. Only the host can attest settlement."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from muad_contracts.model_pool import RemoteCompletionProof

from .errors import (
    ModelNotSentError,
    ModelOutcomeUnknown,
    ModelProviderError,
    ProviderRateLimited,
    ProviderRejected,
)

if TYPE_CHECKING:
    from .provider import ModelProvider, ModelRequest, ModelResponse

type AttemptHook = Callable[[ModelAttempt], Awaitable[None]]
type AttemptOutcome = Literal["NOT_GRANTED", "NOT_SENT", "RATE_LIMITED", "REJECTED",
                              "SUCCEEDED", "DIRECT_SUCCEEDED", "UNKNOWN"]


@dataclass(slots=True)
class _Hooks:
    start: AttemptHook | None
    end: AttemptHook | None
    skip_summary: bool


_hooks: ContextVar[_Hooks | None] = ContextVar("model_attempt_hooks", default=None)


@contextmanager
def model_events(start: AttemptHook | None, end: AttemptHook | None, skip_summary: bool) -> Iterator[None]:
    """Summary generation runs inside compaction and shares this execution's event sink."""
    token = _hooks.set(_Hooks(start, end, skip_summary))
    try:
        yield
    finally:
        _hooks.reset(token)


@dataclass(frozen=True, slots=True)
class ModelRetry:
    logical_call_id: UUID
    spent: int
    retry_after: float | None = None
    deferrals: int = 0


@dataclass(slots=True)
class ModelAttempt:
    logical_call_id: UUID = field(default_factory=uuid4)
    ordinal: int = 1
    purpose: Literal["MAIN", "SUMMARY"] = "MAIN"
    call_attempt_id: UUID = field(default_factory=uuid4)
    outcome: AttemptOutcome = "UNKNOWN"
    settled: bool = False
    reserved: bool = False
    retry_after: float | None = None
    deferrals: int = 0
    previous_reply: tuple[UUID, Literal["DISCARDED", "CONSUMED"]] | None = None
    _open: bool = False

    @property
    def retries_used(self) -> int:
        return self.ordinal - 1 + self.deferrals

    def _identity(self) -> dict[str, object]:
        return {
            "logical_call_id": str(self.logical_call_id), "call_attempt_id": str(self.call_attempt_id),
            "attempt_no": self.ordinal, "purpose": self.purpose, "deferrals": self.deferrals,
        }

    def started(self, model_id: UUID, deadline_at: datetime | None) -> dict[str, object]:
        data = {
            **self._identity(), "model_ref_id": str(model_id),
            "deadline_at": deadline_at.isoformat() if deadline_at else None,
        }
        if self.ordinal == 1 and self.previous_reply is not None:
            key, decision = self.previous_reply
            data["previous_reply"] = {"call_attempt_id": str(key), "decision": decision}
        return data

    def completed(self) -> dict[str, object]:
        return {
            **self._identity(), "outcome": self.outcome, "settled": self.settled,
            "retry_after": self.retry_after,
        }

    async def _start(self) -> None:
        hooks = _hooks.get()
        if hooks and hooks.start:
            await hooks.start(self)
        self._open = True

    async def _close(self) -> None:
        hooks = _hooks.get()
        if self._open and hooks and hooks.end:
            self._open = False
            await hooks.end(self)

    async def reselect(self) -> None:
        if self.outcome != "NOT_SENT" or not self.settled:
            raise ModelOutcomeUnknown()
        await self._close()
        self.call_attempt_id = uuid4()
        self.ordinal += 1
        self.reserved = self.settled = False
        self.outcome = "UNKNOWN"
        await self._start()

    def received(self, response: ModelResponse) -> None:
        if response.finish_reason and not self.reserved:
            self.outcome = "DIRECT_SUCCEEDED"

    def confirm(self, outcome: AttemptOutcome) -> None:
        self.outcome = outcome
        self.settled = outcome != "UNKNOWN"

    @asynccontextmanager
    async def track(self) -> AsyncIterator[None]:
        await self._start()
        try:
            yield
        except ModelProviderError as exc:
            if isinstance(exc, ModelNotSentError) and not self.reserved:
                self.outcome = "NOT_GRANTED"
            elif isinstance(exc, (ProviderRateLimited, ProviderRejected)) and not self.reserved:
                self.outcome = "RATE_LIMITED" if isinstance(exc, ProviderRateLimited) else "REJECTED"
            if isinstance(exc, ProviderRateLimited):
                self.retry_after = exc.retry_after
            if self.outcome == "UNKNOWN" or (self.reserved and not self.settled):
                raise ModelOutcomeUnknown() from exc
            raise
        finally:
            await self._close()


def rejection_proof(exc: BaseException) -> RemoteCompletionProof | None:
    if not isinstance(exc, (ProviderRateLimited, ProviderRejected)):
        return None
    return RemoteCompletionProof(
        kind="PROVIDER_CONFIRMED",
        reference="http-429" if isinstance(exc, ProviderRateLimited) else "http-4xx",
        completed_at=datetime.now(UTC),
    )


async def complete_summary(provider: ModelProvider, request: ModelRequest) -> ModelResponse:
    hooks = _hooks.get()
    if hooks and hooks.skip_summary:
        raise ModelOutcomeUnknown()
    request.attempt.purpose = "SUMMARY"
    try:
        async with request.attempt.track():
            response = await provider.complete(request)
            request.attempt.received(response)
            if not response.finish_reason:
                raise ModelOutcomeUnknown()
            return response
    except Exception:
        if hooks and request.attempt.outcome == "UNKNOWN":
            hooks.skip_summary = True
        raise
