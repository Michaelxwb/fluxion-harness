"""Source-authorized renewal and bounded shutdown of a single host execution.

The caller must own all work/clients in this segment. Its close_clients receipt
must confirm child-group and host socket termination, not just cancel IPC tasks.
No app lease acquisition, policy initialization or business retries happen here.
"""
from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Awaitable, Callable

from muad_logging import get_logger

from .egress_identity_registry import IdentityUnavailable
from .egress_segments import FencedRedisMeter
from .egress_source_authority import AuthorizedSegment, PGSegmentAuthority, SourceClaim, SourceReader
from .shared_redis import MeteringUnavailable

logger = get_logger(__name__)


class SourceSegmentSupervisor:
    def __init__(self, *, authority: PGSegmentAuthority, execution_id: uuid.UUID,
                 claim: SourceClaim, reader: SourceReader, meter: FencedRedisMeter,
                 refresh_seconds: float, stop_margin_seconds: float,
                 close_clients: Callable[[], Awaitable[None]],
                 on_detached: Callable[[asyncio.Task[None]], None] | None = None) -> None:
        if any(not math.isfinite(v) or v <= 0 for v in (refresh_seconds, stop_margin_seconds)):
            raise ValueError("positive finite refresh and stop margin required")
        if str(execution_id) != meter.grant.execution_id:
            raise ValueError("source execution and bound meter must agree")
        self._authority, self._execution_id = authority, execution_id
        self._claim, self._reader, self._meter = claim, reader, meter
        self._refresh_seconds, self._stop_margin = refresh_seconds, stop_margin_seconds
        self._close_clients = close_clients
        self._on_detached = on_detached
        self._stop_at: float | None = None
        self._bound: AuthorizedSegment | None = None
        self._used = False

    def _stop_deadline_error(self) -> IdentityUnavailable:
        message = "source execution reached its safe stop deadline"
        return self._bound.expiry_error(message) if self._bound else IdentityUnavailable(message)

    async def _refresh(self) -> None:
        # Refresh cadence is not an I/O timeout. PG pool checkout/pre-ping may
        # exceed one cadence; the shutdown margin still bounds authorization.
        started = time.monotonic()
        limit = started + self._stop_margin
        if self._stop_at is not None:
            limit = min(limit, self._stop_at)
        try:
            async with asyncio.timeout(max(limit - time.monotonic(), 0)):
                bound = await self._authority.authorize(self._execution_id, self._claim, self._reader)
                if bound.grant != self._meter.grant:
                    raise IdentityUnavailable("source authorization changed execution segment")
                stop_at = bound.local_deadline - self._stop_margin
                if stop_at <= time.monotonic():
                    raise bound.expiry_error("source lease has no safe execution interval")
                async with asyncio.timeout(max(stop_at - time.monotonic(), 0)):
                    await self._meter.activate(lease_seconds=bound.remaining_seconds(),
                                               stop_margin_seconds=self._stop_margin)
                if time.monotonic() >= stop_at:
                    raise bound.expiry_error("source lease expired during activation")
                self._stop_at, self._bound = stop_at, bound
        except TimeoutError as exc:
            if self._stop_at is not None and time.monotonic() >= self._stop_at:
                raise self._stop_deadline_error() from exc
            logger.error(
                "egress_source_renewal_timeout",
                extra={
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "refresh_seconds": self._refresh_seconds,
                    "stop_margin_seconds": self._stop_margin,
                    "timeout_budget_ms": int((limit - started) * 1000),
                },
            )
            raise IdentityUnavailable("source renewal exceeded safe deadline") from exc

    async def _watch(self) -> None:
        while self._stop_at is not None:
            remaining = self._stop_at - time.monotonic()
            if remaining <= 0:
                raise self._stop_deadline_error()
            await asyncio.sleep(min(self._refresh_seconds, remaining))
            if self._stop_at is not None and time.monotonic() >= self._stop_at:
                raise self._stop_deadline_error()
            await self._refresh()

    async def _stop[T](self, work: asyncio.Task[T]) -> None:
        if not work.done():
            work.cancel()
        close = asyncio.create_task(_invoke(self._close_clients))
        try:
            # wait() also bounds a close callback that suppresses cancellation.
            _, pending = await asyncio.wait({work, close}, timeout=self._stop_margin)
            if pending:
                raise IdentityUnavailable("execution termination not confirmed")
            close.result()
            await asyncio.gather(work, return_exceptions=True)
        except Exception as exc:
            raise IdentityUnavailable("execution termination not confirmed") from exc
        finally:
            for task in (work, close):
                if not task.done():
                    task.cancel()
                task.add_done_callback(_retrieve_result)
        try:
            await asyncio.wait_for(self._meter.confirm_stopped(), self._stop_margin)
        except MeteringUnavailable:
            # Local closure is established. Keep Redis conservative on uncertainty.
            logger.warning("egress_segment_stop_receipt_unavailable")
        except TimeoutError:
            logger.warning("egress_segment_stop_receipt_timeout")

    async def run[T](
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        keep_alive: asyncio.Event | None = None,
    ) -> T:
        if self._used:
            raise IdentityUnavailable("execution supervisor is single-use")
        self._used = True
        await self._refresh()  # Never start business without both PG and Redis grants.
        work = asyncio.create_task(_invoke(operation))
        watch = asyncio.create_task(self._watch())
        detached: asyncio.Task[None] | None = None
        try:
            await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
            if watch.done():
                await watch
            if self._stop_at is None or time.monotonic() >= self._stop_at:
                raise self._stop_deadline_error()
            result = await work
            if keep_alive is not None and not keep_alive.is_set():
                detached = asyncio.create_task(
                    self._finish_detached(watch, keep_alive, work),
                    name="egress-detached-cleanup",
                )
                if self._on_detached is not None:
                    self._on_detached(detached)
                return result
            return result
        finally:
            if detached is None:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
                await self._stop(work)

    async def _finish_detached(
        self,
        watch: asyncio.Task[None],
        keep_alive: asyncio.Event,
        work: asyncio.Task[object],
    ) -> None:
        waiter = asyncio.create_task(keep_alive.wait())
        try:
            done, _ = await asyncio.wait({watch, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                try:
                    await watch
                except Exception as exc:  # noqa: BLE001 - source authorization/renewal ended
                    logger.warning(
                        "egress_detached_source_stopped",
                        extra={"error_type": type(exc).__name__},
                    )
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
            try:
                await self._stop(work)
            except Exception as exc:  # noqa: BLE001 - background cleanup must stay visible
                logger.warning(
                    "egress_detached_stop_failed",
                    extra={"error_type": type(exc).__name__},
                )


def _retrieve_result[T](task: asyncio.Future[T]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("egress_segment_unconfirmed_work_failed")


async def _invoke[T](operation: Callable[[], Awaitable[T]]) -> T:
    return await operation()
