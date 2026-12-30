"""有界执行槽：本地有槽才 PG claim，每个槽独立监督、独立回收。

- **本地槽先于 PG 领取**：`claim_and_submit` 先看本进程的空闲槽，没有槽就直接返回 False，
  `claim` 一次都不会被调用（design §3.2「每个工作进程先获得本地槽，再在短事务中 claim；
  没有槽不领取」）。这把原先"每 tick 最多领 16 条、总量不设上限"的无界并发换成有界监督。
- **每个槽独立监督**：一个片段就是一个独立 asyncio 任务 + 独立完成回调；单槽卡死/超时/异常
  只占自己的槽，不阻塞其它槽，也不阻塞心跳/回收/控制等各自独立的循环。
- **槽释放与 Run 终态解耦**：片段结束（终态、WAITING_TOOL/WAITING_INPUT、租约丢失、异常）
  即释放槽；`reclaim_stale_executions` 按 PG 行事实回收那些"Run 已不再由本实例持有"的卡死槽。
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from uuid import UUID

from muad_contracts import RunStatus
from muad_logging import get_logger
from sqlalchemy import func, select

from ...infrastructure.db import SessionFactory
from ...infrastructure.models.runtime import RunRecord
from ..runtime_wakeup import RuntimeWakeupHint

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ClaimedExecution:
    run_id: UUID
    epoch: int
    execute: Callable[[], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class ExecutionSlot:
    run_id: UUID
    epoch: int
    task: asyncio.Task[object]


Claim = Callable[[frozenset[UUID]], Awaitable[ClaimedExecution | None]]


class ExecutionSupervisor:
    """有界执行槽：并发上限由装配根按 `RUNTIME_EXECUTION_CONCURRENCY` 注入。"""

    def __init__(self, *, max_concurrency: int = 8, close_timeout_sec: float = 10) -> None:
        if isinstance(max_concurrency, bool) or not 1 <= max_concurrency <= 256:
            raise ValueError("invalid execution slot budget")
        if close_timeout_sec <= 0:
            raise ValueError("invalid supervisor close budget")
        self._limit = max_concurrency
        self._lock = asyncio.Lock()
        self._closing = False
        self._tasks: dict[UUID, ExecutionSlot] = {}
        self._wakeup: RuntimeWakeupHint | None = None
        self._scanned_generation: int | None = None
        self._release_hints: dict[UUID, Callable[[], None]] = {}
        self._queued: dict[UUID, asyncio.TimerHandle] = {}
        self._waiters: dict[UUID, asyncio.Future[None]] = {}
        self._yielding: set[UUID] = set()
        #: 已占槽但仍在锁外做 claim 的数量：槽预算 = 运行中 + 在领，防止并发领取超发
        self._pending = 0
        self._slot_released = asyncio.Event()
        self._timeout = close_timeout_sec

    @property
    def slot_limit(self) -> int:
        return self._limit

    @property
    def execution_count(self) -> int:
        return len(self._tasks)

    @property
    def free_slots(self) -> int:
        return max(self._limit - len(self._tasks) - self._pending, 0)

    @contextmanager
    def watch_queue(self, wakeup: RuntimeWakeupHint) -> Iterator[None]:
        """只在续跑泵运行期间为它预留机会。泵关闭或被取消时立即解除。"""
        if self._wakeup is not None:
            raise RuntimeError("continuation pump already running")
        self._wakeup = wakeup
        try:
            yield
        finally:
            self._wakeup = None
            self._scanned_generation = None

    @property
    def scan_pending(self) -> bool:
        return (
            self._wakeup is not None
            and self._scanned_generation != self._wakeup.generation("continuation")
        )

    def request_scan(self) -> None:
        if self._wakeup is not None and not self.scan_pending:
            self._wakeup.wake_local("continuation")

    async def wait_for_slot(self) -> bool:
        # 唤醒、慢扫或已知积压才到这里。满槽不轮询，直到全局领取可以占用首个空槽。
        self._scanned_generation = None
        while not self.free_slots and not self._closing:
            self._slot_released.clear()
            await self._slot_released.wait()
        if self._wakeup is not None:
            self._scanned_generation = self._wakeup.generation("continuation")
        return not self._closing

    async def wait_for_request(self, timeout: float) -> None:
        """扫描已结束或连续无进展，归还预留机会。新提示和慢扫仍会唤醒。"""
        if self._wakeup is not None and not self._closing:
            self._scanned_generation = self._wakeup.generation("continuation")
            await self._wakeup.wait(timeout, topic="continuation")

    def active_slots(self) -> tuple[ExecutionSlot, ...]:
        return tuple(self._tasks.values())

    def active_runs(self) -> frozenset[UUID]:
        """领取时排除本地仍在执行或收尾的 Run。"""
        return frozenset(self._tasks)

    def defer_if_active(self, run_id: UUID, wake: Callable[[], None]) -> bool:
        """上一片段还在收尾时，合并同一 Run 的重查提示，释放槽后只唤醒一次。"""
        if run_id not in self._tasks:
            return False
        self._release_hints[run_id] = wake
        return True

    def note_queued(self, run_id: UUID, *, ttl_sec: float) -> None:
        """直领遇阻只是本地提示。其他副本可能已领取，最多保留一个内联窗口。"""
        if self._closing or self.free_slots or run_id in self._tasks or run_id in self._queued:
            return
        if len(self._queued) < self._limit:
            self._queued[run_id] = asyncio.get_running_loop().call_later(
                ttl_sec, self.forget_queued, run_id
            )
            self._wake_waiters()

    def forget_queued(self, run_id: UUID) -> None:
        expiry = self._queued.pop(run_id, None)
        if expiry is not None:
            expiry.cancel()

    def _clear_queued(self) -> None:
        for expiry in self._queued.values():
            expiry.cancel()
        self._queued.clear()

    def _needs_slot(self) -> bool:
        # 在途领取可能正好命中排队的 Run，等实际占满后才让位。
        return (
            not self._closing and len(self._tasks) == self._limit
            and len(self._queued) > len(self._yielding)
        )

    def _wake_waiters(self) -> None:
        if not self._waiters or not self._needs_slot():
            return
        for signal in islice(self._waiters.values(), len(self._queued) - len(self._yielding)):
            if not signal.done():
                signal.set_result(None)

    async def wait_for_pressure(
        self, run_id: UUID, task: asyncio.Task[object], *, deadline: float,
        can_yield: Callable[[], bool],
    ) -> None:
        """只有已占槽的片段能让位。唤醒后与消费提示之间不再挂起。"""
        loop = asyncio.get_running_loop()
        while not task.done() and loop.time() < deadline:
            owner = self._tasks.get(run_id)
            if owner is None or run_id in self._waiters or run_id in self._yielding:
                break
            signal = loop.create_future()
            self._waiters[run_id] = signal
            self._wake_waiters()
            try:
                await asyncio.wait(
                    (task, signal), timeout=deadline - loop.time(), return_when=asyncio.FIRST_COMPLETED
                )
                if task.done() or not signal.done() or self._closing or owner.task.cancelling():
                    break
                if not can_yield() or owner.task.done() or owner is not self._tasks.get(run_id):
                    break
                if self._needs_slot():
                    self._yielding.add(run_id)
                    return
            finally:
                signal.cancel()
                del self._waiters[run_id]
                self._wake_waiters()
        if not task.done() and loop.time() < deadline:
            await asyncio.wait((task,), timeout=deadline - loop.time())

    def _release_slot(self, run_id: UUID | None = None) -> None:
        if run_id is not None:
            self._yielding.discard(run_id)
        # 可能跳锁乱序补位。空槽足够才清空，否则由 _start 按实际领取的 ID 消除提示。
        if self._queued and len(self._queued) <= self.free_slots:
            self._clear_queued()
        self._slot_released.set()

    async def claim_and_submit(
        self, claim: Claim, *, on_full: Callable[[], None] | None = None
    ) -> bool:
        """直领传 on_full，泵从全局队列领取。锁内占槽，锁外访问 PG。"""
        async with self._lock:
            if self._closing:
                return False
            slots = self.free_slots
            if not slots or (on_full is not None and slots == 1 and self.scan_pending):
                if on_full is not None:
                    on_full()
                    self.request_scan()
                return False
            self._pending += 1
        admitted = None
        submitted = False
        try:
            admitted = await claim(self.active_runs())
        finally:
            async with self._lock:
                self._pending -= 1
                if admitted is not None and not self._closing and admitted.run_id not in self._tasks:
                    self._start(admitted)
                    submitted = True
                else:
                    self._release_slot()
        return submitted

    def reclaim(self, slot: ExecutionSlot) -> bool:
        """槽对象冻结了任务和代次，比较与取消间不挂起。"""
        if self._tasks.get(slot.run_id) is not slot or slot.task.done() or slot.task.cancelling():
            return False
        return slot.task.cancel()

    def _start(self, claimed: ClaimedExecution) -> None:
        async def invoke() -> object:
            return await claimed.execute()

        run_id = claimed.run_id
        task: asyncio.Task[object] = asyncio.create_task(invoke(), name=f"run:{run_id}:{claimed.epoch}")
        slot = ExecutionSlot(run_id, claimed.epoch, task)
        self._tasks[run_id] = slot
        self.forget_queued(run_id)
        self._wake_waiters()
        task.add_done_callback(lambda _: self._finished(slot))

    def _finished(self, slot: ExecutionSlot) -> None:
        """迟到或重复回调不能移除同一 Run 的新片段，也不能消费其释放提示。"""
        run_id, task = slot.run_id, slot.task
        if self._tasks.get(run_id) is not slot:
            return
        del self._tasks[run_id]
        self._release_slot(run_id)
        wake = self._release_hints.pop(run_id, None)
        if wake is not None and not self._closing:
            wake()
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "supervised_run_failed",
                extra={"run_id": str(run_id), "error_type": type(error).__name__},
                exc_info=error,
            )

    async def close(self) -> None:
        async with self._lock:
            self._closing = True
            self._clear_queued()
            self._slot_released.set()
            self.request_scan()
            tasks = tuple(slot.task for slot in self._tasks.values())
            for task in tasks:
                task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self._timeout)
            if pending:
                logger.error("supervisor_close_timeout", extra={"pending_count": len(pending)})
                raise TimeoutError("run executions did not stop within close budget")
        self._tasks.clear()


async def reclaim_stale_executions(
    factory: SessionFactory,
    supervisor: ExecutionSupervisor,
    *,
    instance_id: str,
    now: datetime | None = None,
) -> int:
    """独立监督回收：取消已不再由本实例持有的本地片段，释放它们的槽。

    归属判据只用 **PG 行事实**（`RUNNING` + `lease_owner` 为本实例 + 租约未过期），租约
    比较取 **PG 服务端时钟**（B-235；`now` 仅测试注入）：本机墙钟偏差既不能把有效租约判成
    失约、也不能把失约判成有效。这里**不**用任何时钟判定业务绝对期限——那由 `expire_runs`
    的 PG 时钟扫描负责，超时行会先变成终态，再在这里被回收。
    """
    active = supervisor.active_slots()
    if not active:
        return 0
    instant = now if now is not None else func.statement_timestamp()
    async with factory() as session:
        rows = await session.execute(
            select(RunRecord.id, RunRecord.execution_epoch).where(
                RunRecord.id.in_([slot.run_id for slot in active]),
                RunRecord.status == RunStatus.RUNNING,
                RunRecord.lease_owner == instance_id,
                RunRecord.lease_until > instant,
                RunRecord.is_deleted.is_(False),
            )
        )
        owned = {(run_id, epoch) for run_id, epoch in rows}
    return sum(
        supervisor.reclaim(slot)
        for slot in active if (slot.run_id, slot.epoch) not in owned
    )
