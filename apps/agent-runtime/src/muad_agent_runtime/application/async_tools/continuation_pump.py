"""PostgreSQL wakeup facts feed process-owned supervised execution segments."""

from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from uuid import UUID

from muad_logging import get_logger

from ...infrastructure.db import SessionFactory
from ...infrastructure.models.runtime import RunRecord
from ...metrics import RUNTIME_MAINTENANCE_METRIC, record_outcome
from ..runtime_wakeup import RuntimeWakeupHint
from .continuation_service import (
    CANDIDATE_PAGE_SIZE,
    ClaimCursor,
    ContinuationCandidate,
    claim_from_page,
    continuation_candidates,
)
from .supervisor import ClaimedExecution, ExecutionSupervisor

logger = get_logger(__name__)
_MAX_PAGES_PER_BATCH = 2


class ContinuationPump:
    def __init__(
        self,
        factory: SessionFactory,
        supervisor: ExecutionSupervisor,
        execute: Callable[[RunRecord], Awaitable[None]],
        *,
        instance_id: str,
        lease_sec: int,
        poll_sec: float = 1,
        batch_size: int = 16,
        wakeup: RuntimeWakeupHint | None = None,
    ) -> None:
        self._factory, self._supervisor, self._execute = factory, supervisor, execute
        self._instance, self._lease, self._poll, self._batch = instance_id, lease_sec, poll_sec, batch_size
        self._wakeup = wakeup or RuntimeWakeupHint()
        self._wake_local = partial(self._wakeup.wake_local, "continuation")
        self._until: datetime | None = None
        self._after: ClaimCursor | None = None
        self._pending = False

    async def run_once(self) -> int:
        page: deque[ContinuationCandidate] = deque()
        after, until, position = self._after, self._until, None
        self._pending = False
        pages = 0

        async def claim(_excluded: frozenset[UUID]) -> ClaimedExecution | None:
            nonlocal page, after, until, pages, position
            while page or not pages or after is not None:
                async with self._factory() as session:
                    if not page:
                        if pages == _MAX_PAGES_PER_BATCH:
                            return None
                        # 首槽预留后才查 PG；完整页耗尽仍可能有积压，按原顺序跨页。
                        page = await continuation_candidates(session, frozenset(), after=after, until=until)
                        if page and until is None:
                            until = page[0].scanned_at
                        pages += 1
                        after = page[-1].cursor if len(page) == CANDIDATE_PAGE_SIZE else None
                    # PG 可能已就绪而本地同 Run 的上一片段还在收尾。只为这些候选登记
                    # 一次释放提示，避免空扫描或无关 Run 结束时唤醒。
                    if self._supervisor.execution_count:
                        page = deque(
                            item for item in page
                            if not self._supervisor.defer_if_active(item.id, self._wake_local)
                        )
                    if not page:
                        continue
                    run, position = await claim_from_page(session, page, self._instance, self._lease)
                if run is not None:
                    return ClaimedExecution(run.id, run.execution_epoch, partial(self._execute, run))
                if page:
                    # 会话锁后失效或下层冲突。刷新剩余候选，避免逐个试锁旧页。
                    after = position
                    page.clear()
            return None

        started = 0
        for _ in range(self._batch):
            if not await self._supervisor.claim_and_submit(claim):
                break
            started += 1
        if pages:
            self._after = position if page else after
            self._until = until if self._after else None
        self._pending = bool(page) or after is not None
        return started

    async def run_forever(self) -> None:
        retried = False
        with self._supervisor.watch_queue(self._wakeup):
            while await self._supervisor.wait_for_slot():
                try:
                    started = await self.run_once()
                except Exception:
                    record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "resume"})
                    logger.exception("continuation_pump_failed")
                else:
                    record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "resume"})
                    # 余页或扫描中到达的新提示可立即续扫。连续抢空只重查一次，避免提示风暴。
                    if (self._pending or self._supervisor.scan_pending) and (started or not retried):
                        retried = not started
                        continue
                retried = False
                await self._supervisor.wait_for_request(self._poll)
