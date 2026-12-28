"""Process-local active-registry tick batcher shared by Runtime and Worker control loops.

The batcher owns only an in-memory registry and a single asyncio task per running loop. It
performs no storage IO: hosts inject an async ``tick`` callback that receives a snapshot of
active entries and applies batching/authority rules. Entries keep the last tick timestamp so
hosts can preserve per-item cadence without querying storage to discover work.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Hashable, Iterable
from dataclasses import dataclass
from uuid import UUID

from muad_logging import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class TickEntry[T]:
    key: Hashable
    value: T
    last_tick_at: float = 0.0


type TickCallback[T] = Callable[[tuple[TickEntry[T], ...]], Awaitable[None]]


class TickBatcher[T]:
    """One loop task ticking the active registry at a fixed cadence.

    - ``register`` / ``unregister`` mutate the active set in memory without forcing a tick.
    - The first registration starts the loop; later ticks run on interval or explicit ``wake()``.
    - Callback failures are logged and exposed via ``last_error`` without killing the loop.
    - When the registry becomes empty the loop exits; the next registration restarts it.
    """

    def __init__(
        self,
        *,
        interval_sec: float,
        tick: TickCallback[T],
        name: str = "tick-batcher",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_sec <= 0:
            raise ValueError("tick interval must be positive")
        if not name or len(name) > 128:
            raise ValueError("invalid tick batcher name")
        self._interval_sec = float(interval_sec)
        self._tick = tick
        self._name = name
        self._clock = clock
        self._entries: dict[Hashable, TickEntry[T]] = {}
        self._wake = asyncio.Event()
        self._forced_tick = False
        self._task: asyncio.Task[None] | None = None
        self._ticks = 0
        self._failures = 0
        self.last_error: str | None = None
        self.last_batch_size = 0

    @property
    def interval_sec(self) -> float:
        return self._interval_sec

    @property
    def name(self) -> str:
        return self._name

    @property
    def ticks(self) -> int:
        return self._ticks

    @property
    def failures(self) -> int:
        return self._failures

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def register(self, key: Hashable, value: T) -> None:
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = TickEntry(key=key, value=value)
        else:
            entry.value = value
        self._ensure_loop()

    def unregister(self, key: Hashable) -> None:
        self._entries.pop(key, None)
        if not self._entries:
            self._wake.set()

    def entries(self) -> tuple[TickEntry[T], ...]:
        return tuple(self._entries.values())

    def get(self, key: Hashable) -> TickEntry[T] | None:
        return self._entries.get(key)

    def wake(self) -> None:
        self._forced_tick = True
        self._ensure_loop()
        self._wake.set()

    def _ensure_loop(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=self._name)

    async def _run(self) -> None:
        self._wake.clear()
        try:
            while self._entries or self._forced_tick:
                self._forced_tick = False
                entries = tuple(self._entries.values())
                self.last_batch_size = len(entries)
                started = self._clock()
                try:
                    await self._tick(entries)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a tick failure must not kill scheduling
                    self._failures += 1
                    self.last_error = type(exc).__name__
                    logger.warning(
                        "tick_batcher_failed name=%s error=%s batch=%d",
                        self._name,
                        type(exc).__name__,
                        len(entries),
                    )
                else:
                    self.last_error = None
                finally:
                    finished = self._clock()
                    for entry in entries:
                        current = self._entries.get(entry.key)
                        if current is entry:
                            current.last_tick_at = finished
                self._ticks += 1
                if not self._entries and not self._forced_tick:
                    break
                if not self._entries:
                    continue
                await self._wait_next(started)
        finally:
            self._task = None

    async def _wait_next(self, started: float) -> None:
        elapsed = max(0.0, self._clock() - started)
        timeout = max(0.0, self._interval_sec - elapsed)
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=timeout)
        except TimeoutError:
            pass
        self._wake.clear()

    async def aclose(self) -> None:
        task = self._task
        self._entries.clear()
        self._wake.set()
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def probe_cancel_hints[S](
    targets: Iterable[tuple[S, UUID]],
    read_many: Callable[[S, list[UUID]], Awaitable[set[UUID]]],
    *, timeout: float, failure_log: str,
) -> tuple[set[UUID], int, bool]:
    """One bounded read per distinct store. An unavailable store leaves PG authoritative."""
    groups: dict[int, tuple[S, list[UUID]]] = {}
    for store, key in targets:
        group = id(store)
        if group not in groups:
            groups[group] = (store, [])
        groups[group][1].append(key)
    hits: set[UUID] = set()
    operations = 0
    for store, keys in groups.values():
        try:
            async with asyncio.timeout(timeout):
                hits.update(await read_many(store, keys))
            operations += 1
        except Exception as exc:
            logger.warning(failure_log, extra={"error_type": type(exc).__name__, "batch": len(keys)})
    return hits, operations, operations != len(groups)


@dataclass(slots=True)
class Renewal[I, T]:
    identity: I
    lease_sec: float
    future: asyncio.Future[T]
    deadline: float | None = None


def pending_renewal[I, T](request: Renewal[I, T]) -> bool:
    if request.future.done():
        return False
    if request.deadline is not None and request.deadline <= asyncio.get_running_loop().time():
        request.future.set_exception(TimeoutError("renewal deadline expired"))
        return False
    return True


async def drain_renewals[I, T](
    queue: list[Renewal[I, T]], size: int, budget: float,
    process: Callable[[list[Renewal[I, T]]], Awaitable[None]], wake: Callable[[], None],
) -> None:
    pending = [item for item in queue if pending_renewal(item)]
    queue.clear()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    try:
        for index in range(0, len(pending), size):
            chunk = [r for r in pending[index:index + size] if pending_renewal(r)]
            if chunk:
                await process(chunk)
            if loop.time() >= deadline:
                queue[:0] = [r for r in pending[index + size:] if pending_renewal(r)]
                break
    except BaseException as exc:
        for item in pending:
            if item.future.done():
                continue
            if isinstance(exc, Exception):
                item.future.set_exception(exc)
            else:
                item.future.cancel()
        raise
    if queue:
        wake()


@dataclass(slots=True)
class RenewalBatch[I, K: Hashable, T]:
    key: Callable[[Renewal[I, T]], K]
    batch: Callable[[list[Renewal[I, T]]], Awaitable[dict[K, T]]]
    single: Callable[[Renewal[I, T]], Awaitable[T]]
    missing: T
    budget: float
    query_timeout: float
    reserve: float
    concurrency: int

    async def run(self, chunk: list[Renewal[I, T]], queue: list[Renewal[I, T]]) -> tuple[int, int, bool]:
        groups: dict[K, list[Renewal[I, T]]] = {}
        for item in chunk:
            if pending_renewal(item):
                groups.setdefault(self.key(item), []).append(item)
        if not groups:
            return 0, 0, True
        now = asyncio.get_running_loop().time()
        end = now + self.budget
        limits = [r.deadline for r in chunk if r.deadline is not None]
        remaining = min([end, *limits]) - now
        timeout = min(self.query_timeout, remaining - min(self.reserve, remaining / 2))
        try:
            async with asyncio.timeout(timeout):
                results = await self.batch([items[0] for items in groups.values()])
        except Exception as exc:
            logger.warning("renew_batch_failed", extra={"error_type": type(exc).__name__})
            return await self._fallback(list(groups.values()), queue, end)
        for key, items in groups.items():
            for item in items:
                if pending_renewal(item):
                    item.future.set_result(results.get(key, self.missing))
        return 1, len(groups), True

    async def _fallback(
        self, groups: list[list[Renewal[I, T]]], queue: list[Renewal[I, T]], end: float,
    ) -> tuple[int, int, bool]:
        loop = asyncio.get_running_loop()
        waiting = iter(groups)
        attempts = 0
        failed = False

        async def worker() -> None:
            nonlocal attempts, failed
            while loop.time() < end:
                group = next(waiting, None)
                if group is None:
                    break
                live = [r for r in group if pending_renewal(r)]
                if not live:
                    continue
                attempts += 1
                last = max(r.deadline if r.deadline is not None else end for r in live)
                try:
                    async with asyncio.timeout_at(min(last, end, loop.time() + self.query_timeout)):
                        value = await self.single(live[0])
                except Exception as exc:
                    failed = True
                    logger.warning("renew_row_failed", extra={"error_type": type(exc).__name__})
                    for item in live:
                        if pending_renewal(item):
                            item.future.set_exception(exc)
                else:
                    for item in live:
                        if pending_renewal(item):
                            item.future.set_result(value)

        async with asyncio.TaskGroup() as tasks:
            for _ in range(min(len(groups), self.concurrency)):
                tasks.create_task(worker())
        queue[:0] = [item for group in waiting for item in group if pending_renewal(item)]
        return 1 + attempts, len(groups), not failed


__all__ = [
    "Renewal", "RenewalBatch", "TickBatcher", "TickEntry", "TickCallback",
    "drain_renewals", "probe_cancel_hints",
]
