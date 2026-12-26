"""PostgreSQL wakeup facts feed process-owned supervised execution segments."""

from collections import deque
from collections.abc import Awaitable, Callable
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
from .supervisor import ExecutionSupervisor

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
        self._after: ClaimCursor | None = None
        self._pending = False

    async def run_once(self) -> int:
        page: deque[ContinuationCandidate] = deque()
        after, self._after = self._after, None
        self._pending = False
        pages = 0

        async def claim(_excluded: frozenset[UUID]) -> tuple[UUID, Callable[[], Awaitable[object]]] | None:
            nonlocal page, after, pages
            while page or not pages or after is not None:
                async with self._factory() as session:
                    if not page:
                        if pages == _MAX_PAGES_PER_BATCH:
                            self._after = after
                            return None
                        # 首槽预留后才查 PG；完整页耗尽仍可能有积压，按原顺序跨页。
                        page = await continuation_candidates(session, frozenset(), after=after)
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
                    first = page[0].cursor
                    run = await claim_from_page(session, page, self._instance, self._lease)
                if run is not None:
                    return run.id, partial(self._execute, run)
                if page:
                    # 批量跳过后又在锁内失效，从首次失败处刷新，不能抛弃未处理的队尾。
                    page.clear()
                    after = first
            return None

        started = 0
        for _ in range(self._batch):
            if not await self._supervisor.claim_and_submit(claim):
                break
            started += 1
        self._pending = bool(page) or after is not None
        return started

    async def run_forever(self) -> None:
        generation = None
        while True:
            if self._after is None:
                generation = self._wakeup.generation("continuation")
            try:
                await self.run_once()
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "resume"})
                logger.exception("continuation_pump_failed")
            else:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "resume"})
                if not self._supervisor.free_slots:
                    await self._supervisor.wait_for_slot()
                    if self._supervisor.free_slots:
                        continue
                # 预选后提交的结果不在这一页，不能错过领取期间到达的唤醒。
                if self._pending and self._supervisor.free_slots:
                    continue
                if generation != self._wakeup.generation("continuation"):
                    continue
            await self._wakeup.wait(self._poll, topic="continuation")
