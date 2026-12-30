"""Process-owned supervisor for long-running local Sync Skill executions (FEAT-15).

A Sync Skill starts inline through the existing sandbox path. If it is still running when the
inline window expires, the same asyncio task/subprocess is handed to this supervisor
while the Run segment commits a durable LOCAL_SKILL wait and releases its lease/slot. The
supervisor owns lease renewal, cross-Pod cancellation probing, fencing, result commit and
bounded shutdown cleanup; short Sync executions never touch it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from muad_agent_core.agent.continuation import RunnerCheckpoint, WaitDecision
from muad_agent_core.agent.suspension import (
    SuspensionKind,
    SuspensionRequest,
    ToolSuspensionPort,
)
from muad_agent_core.skill import SkillExecutionResult
from muad_agent_core.tools.result_budget import ToolResultBudget
from muad_common import TickBatcher, TickEntry, process_settings
from muad_contracts import (
    OperationStatus,
    OperationWatermark,
    ToolCompletedEvent,
)
from muad_logging import get_logger
from pydantic import JsonValue

from ..infrastructure.db import SessionFactory, get_session_factory
from ..metrics import (
    LOCAL_SKILL_SUPERVISOR_METRIC,
    record_counter,
    record_local_skill_wait,
)
from .async_tools.continuation_service import ExecutionIdentity, try_wait
from .async_tools.local_skill_wait import (
    LocalSkillFenceRejected,
    LocalSkillOwner,
    commit_local_skill_result,
    interrupted_result,
    probe_local_skills_batch,
    record_local_skill_aborted,
    renew_local_skills_batch,
    verify_local_skill_commit,
)
from .async_tools.supervisor import ExecutionSupervisor
from .attachments.output_service import discard_local_completion_artifacts

logger = get_logger(__name__)
LOCAL_SKILL_PROBE_TIMEOUT_SEC = 0.5
LOCAL_SKILL_RENEW_TIMEOUT_SEC = 1.0


@dataclass(frozen=True, slots=True)
class LocalSkillCompletion:
    completed: ToolCompletedEvent
    preview: str | None
    artifact_id: UUID | None
    trust_facts: dict[str, JsonValue]
    exit_reason: str
    artifact_ids: tuple[UUID, ...] = ()


CompletionBuilder = Callable[
    ["LocalSkillEntry", SkillExecutionResult | None, BaseException | None],
    Awaitable[LocalSkillCompletion],
]


@dataclass(slots=True)
class InlineSkillWindow:
    slots: ExecutionSupervisor
    pressure_sec: float
    single_call_id: str | None = None


@dataclass(slots=True)
class LocalSkillWaitConfig:
    """Per-Run runtime wiring for long-running Sync Skill waits."""

    identity: ExecutionIdentity
    actor_user_id: UUID
    conversation_id: UUID
    user_id: UUID
    grace_sec: float
    lease_sec: float
    suspension: LocalSkillSuspension
    supervisor: LocalSkillSupervisor
    result_budget: ToolResultBudget
    artifact_root: str
    window: InlineSkillWindow | None = None
    human_pending: Callable[[], bool] = field(default=lambda: False)
    deferred_audit_snapshot: Callable[[str], dict[str, Any] | None] | None = None
    mark_deferred_handed_off: Callable[[str], None] | None = None

    async def wait_inline(self, call_id: str, task: asyncio.Task[SkillExecutionResult]) -> None:
        window = self.window
        if window is None or window.single_call_id != call_id or window.pressure_sec >= self.grace_sec:
            await asyncio.wait((task,), timeout=self.grace_sec)
            return
        deadline = asyncio.get_running_loop().time() + self.grace_sec
        await asyncio.wait((task,), timeout=window.pressure_sec)
        if not task.done():
            await window.slots.wait_for_pressure(
                self.identity.run_id, task, deadline=deadline, can_yield=lambda: not self.human_pending(),
            )


@dataclass(slots=True)
class LocalSkillEntry:
    owner: LocalSkillOwner
    call_id: str
    tool_name: str
    task: asyncio.Task[SkillExecutionResult]
    cancel_event: asyncio.Event
    ready: asyncio.Event
    lease_sec: float
    complete: CompletionBuilder
    release: Callable[[], Awaitable[None]]
    execution_id: str | None = None
    record_execution: Callable[[SkillExecutionResult | None], None] | None = None
    cancel_reason: str | None = None
    next_renew_at: float = 0.0
    drive: asyncio.Task[None] | None = field(default=None, repr=False)
    committed: bool = False
    completing: bool = False
    claim_started: float = field(default_factory=time.monotonic)
    stop_timer: asyncio.TimerHandle | None = field(default=None, repr=False)

    def record_once(self, result: SkillExecutionResult | None) -> None:
        record, self.record_execution = self.record_execution, None
        if record is not None:
            record(result)

    def arm_lease(self, started: float) -> None:
        if self.cancel_reason is not None or self.drive is None or self.drive.done():
            return
        if self.stop_timer is not None:
            self.stop_timer.cancel()
        self.next_renew_at = started + self.lease_sec / 3
        remaining = started + self.lease_sec * 2 / 3 - time.monotonic()
        if remaining <= 0:
            self.mark_cancel("LEASE_LOST")
            return
        self.stop_timer = asyncio.get_running_loop().call_later(
            remaining, self.mark_cancel, "LEASE_LOST"
        )


    def mark_cancel(self, reason: str) -> None:
        if self.cancel_reason is None:
            self.cancel_reason = reason
            if not self.task.done():
                self.task.cancel()
        self.cancel_event.set()


def _watermark(operation_id: UUID, call_id: str) -> OperationWatermark:
    return OperationWatermark(
        operation_id=operation_id,
        call_id=call_id,
        status=OperationStatus.RUNNING,
    )


class LocalSkillSuspension:
    """Run-level staging for local Skill tool suspensions at the tool-round boundary."""

    def __init__(
        self,
        factory: SessionFactory,
        identity: ExecutionIdentity | None,
        *,
        flush_pending: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._factory = factory
        self._identity = identity
        self._flush_pending = flush_pending
        self._staged: list[tuple[OperationWatermark, asyncio.Event, Callable[[str], None]]] = []
        self._request: SuspensionRequest | None = None
        self._local_reservations = 0
        self._human_owner: str | None = None

    @property
    def suspend_request(self) -> SuspensionRequest | None:
        return self._request

    @property
    def has_staged(self) -> bool:
        return bool(self._staged) or self._local_reservations > 0

    @property
    def human_reserved(self) -> bool:
        return self._human_owner is not None

    def try_reserve_human(self, owner: str) -> bool:
        """Synchronously reserve this round for a human/memory suspension."""
        if not owner or self._human_owner is not None or self._local_reservations > 0:
            return False
        self._human_owner = owner
        return True

    def release_human(self, owner: str) -> None:
        if self._human_owner == owner:
            self._human_owner = None

    def try_reserve_local(self) -> bool:
        if self._human_owner is not None:
            return False
        self._local_reservations += 1
        return True

    def release_local(self) -> None:
        self._local_reservations = max(0, self._local_reservations - 1)

    def stage(
        self,
        *,
        owner: LocalSkillOwner,
        call_id: str,
        ready: asyncio.Event,
        abort: Callable[[str], None],
    ) -> None:
        watermark = _watermark(owner.operation_id, call_id)
        self._staged.append((watermark, ready, abort))
        self._rebuild_request()

    def unstage(self, call_id: str) -> None:
        self._staged = [item for item in self._staged if item[0].call_id != call_id]
        self._rebuild_request()

    def _rebuild_request(self) -> None:
        if not self._staged:
            self._request = None
            return
        self._request = SuspensionRequest(
            interrupt_id=uuid.uuid4(),
            reason="LOCAL_SKILL_WAIT",
            prompt="Waiting for the local skill to finish.",
            kind=SuspensionKind.TOOL_OPERATION,
            pending_tool_calls=tuple(item[0] for item in self._staged),
        )

    async def suspend(self, progress: RunnerCheckpoint) -> WaitDecision:
        decision = WaitDecision.FINISH
        identity = self._identity
        try:
            if self._flush_pending is not None:
                await self._flush_pending()
            if identity is None:
                raise RuntimeError("local Skill wait requires a Run execution identity")
            decision = await try_wait(
                self._factory, identity, progress, assistant_text="", prefer_wait=True
            )
        finally:
            staged, self._staged = self._staged, []
            self._request = None
            self._local_reservations = 0
            for _watermark, ready, abort in staged:
                ready.set()
                if decision is not WaitDecision.WAIT:
                    abort("LEASE_LOST")
        return decision


class RuntimeToolSuspension:
    """Runtime ToolSuspensionPort: local Skill waits plus existing Human/memory suspensions."""

    def __init__(
        self,
        *,
        local: LocalSkillSuspension,
        human: ToolSuspensionPort | None = None,
    ) -> None:
        self._local = local
        self._human = human

    @property
    def suspend_request(self) -> SuspensionRequest | None:
        local = self._local.suspend_request
        if local is not None:
            return local
        return self._human.suspend_request if self._human is not None else None

    async def suspend(self, progress: RunnerCheckpoint) -> WaitDecision | None:
        if self._local.suspend_request is not None:
            return await self._local.suspend(progress)
        if self._human is None:
            raise RuntimeError("no suspension request was staged")
        return await self._human.suspend(progress)


class LocalSkillSupervisor:
    """Owns active local Skill tasks, their leases, cancellation probes and cleanup."""

    def __init__(
        self,
        factory_provider: Callable[[], SessionFactory] = get_session_factory,
        *,
        tick_interval_sec: float = 0.25,
        close_timeout_sec: float = 10.0,
    ) -> None:
        if tick_interval_sec <= 0 or close_timeout_sec <= 0:
            raise ValueError("local Skill supervision budgets must be positive")
        self._factory_provider = factory_provider
        self._close_timeout_sec = close_timeout_sec
        self._entries: dict[UUID, LocalSkillEntry] = {}
        self._closing = False
        self._cleanup: set[asyncio.Task[None]] = set()
        self._batcher: TickBatcher[LocalSkillEntry] = TickBatcher(
            interval_sec=tick_interval_sec,
            tick=self._on_tick,
            name="runtime-local-skill-supervisor",
        )
        self.probe_queries = 0
        self.probe_failures = 0
        self.renew_queries = 0
        self.renew_failures = 0

    @property
    def active_count(self) -> int:
        return len(self._entries)

    def active_entries(self) -> tuple[LocalSkillEntry, ...]:
        return tuple(self._entries.values())

    def register(self, entry: LocalSkillEntry) -> None:
        if self._closing:
            raise RuntimeError("local Skill supervisor is closing")
        self._entries[entry.owner.operation_id] = entry
        entry.drive = asyncio.create_task(
            self._drive(entry), name=f"local-skill:{entry.owner.operation_id}"
        )
        entry.arm_lease(entry.claim_started)
        self._batcher.register(entry.owner.operation_id, entry)
        record_local_skill_wait("WAITING", "ENTERED")

    async def _on_tick(self, entries: tuple[TickEntry[LocalSkillEntry], ...]) -> None:
        active = [
            item.value
            for item in entries
            if isinstance(item.key, UUID)
            and self._entries.get(item.key) is item.value
            and item.value.drive is not None
            and not item.value.drive.done()
        ]
        if not active:
            return
        await self._probe(active)
        await self._renew_due(
            [entry for entry in active if entry.cancel_reason is None]
        )

    async def _probe(self, active: list[LocalSkillEntry]) -> None:
        try:
            probes = await asyncio.wait_for(
                probe_local_skills_batch(
                    self._factory_provider(), [entry.owner for entry in active]
                ),
                timeout=LOCAL_SKILL_PROBE_TIMEOUT_SEC,
            )
        except TimeoutError:
            self.probe_failures += 1
            record_counter(LOCAL_SKILL_SUPERVISOR_METRIC, 1, {"kind": "probe", "status": "TIMEOUT"})
            logger.warning(
                "local_skill_probe_timed_out",
                extra={"batch": len(active), "timeout_sec": LOCAL_SKILL_PROBE_TIMEOUT_SEC},
            )
            return
        except Exception as exc:  # noqa: BLE001 - probe failure degrades, lease expiry still applies
            self.probe_failures += 1
            record_counter(LOCAL_SKILL_SUPERVISOR_METRIC, 1, {"kind": "probe", "status": "FAILED"})
            logger.warning(
                "local_skill_probe_failed",
                extra={"error_type": type(exc).__name__, "batch": len(active)},
            )
            return
        self.probe_queries += 1
        record_counter(LOCAL_SKILL_SUPERVISOR_METRIC, 1, {"kind": "probe", "status": "OK"})
        for entry in active:
            probe = probes.get(entry.owner.operation_id)
            if probe is None or probe.cancel:
                entry.mark_cancel(probe.reason if probe is not None and probe.reason else "LEASE_LOST")

    async def _renew_due(self, active: list[LocalSkillEntry]) -> None:
        now = time.monotonic()
        due = [entry for entry in active if now >= entry.next_renew_at]
        if not due:
            return
        try:
            results = await asyncio.wait_for(
                renew_local_skills_batch(
                    self._factory_provider(),
                    [(entry.owner, entry.lease_sec) for entry in due],
                ),
                timeout=LOCAL_SKILL_RENEW_TIMEOUT_SEC,
            )
        except TimeoutError:
            self.renew_failures += 1
            record_counter(LOCAL_SKILL_SUPERVISOR_METRIC, 1, {"kind": "renew", "status": "TIMEOUT"})
            logger.warning(
                "local_skill_renew_batch_timed_out",
                extra={"batch": len(due), "timeout_sec": LOCAL_SKILL_RENEW_TIMEOUT_SEC},
            )
            for entry in due:
                entry.next_renew_at = now + self._batcher.interval_sec
            return
        except Exception as exc:  # noqa: BLE001 - bounded retry next tick, keep execution alive
            self.renew_failures += 1
            record_counter(LOCAL_SKILL_SUPERVISOR_METRIC, 1, {"kind": "renew", "status": "FAILED"})
            logger.warning(
                "local_skill_renew_batch_failed",
                extra={"error_type": type(exc).__name__, "batch": len(due)},
            )
            for entry in due:
                entry.next_renew_at = now + self._batcher.interval_sec
            return
        self.renew_queries += 1
        record_counter(LOCAL_SKILL_SUPERVISOR_METRIC, 1, {"kind": "renew", "status": "OK"})
        for entry in due:
            key = (
                entry.owner.tenant_id,
                entry.owner.operation_id,
                entry.owner.owner,
                entry.owner.epoch,
            )
            renewed = results.get(key, False)
            if renewed is None:
                entry.next_renew_at = now + self._batcher.interval_sec
            elif renewed:
                entry.arm_lease(now)
            else:
                entry.mark_cancel("LEASE_LOST")

    async def _drive(self, entry: LocalSkillEntry) -> None:
        exit_reason = "INTERRUPTED"
        try:
            await self._wait_transition(entry)
            result, error = await self._collect_task(entry)
            if entry.cancel_reason is not None:
                exit_reason = entry.cancel_reason
                entry.record_once(result)
                return
            exit_reason = await self._complete_and_commit(entry, result, error)
        except asyncio.CancelledError:
            entry.mark_cancel("SHUTDOWN")
            entry.record_once(None)
            raise
        except Exception as exc:  # noqa: BLE001 - one entry failure must not hurt others
            logger.exception(
                "local_skill_supervisor_entry_failed",
                extra={
                    "operation_id": str(entry.owner.operation_id),
                    "error_type": type(exc).__name__,
                },
            )
            exit_reason = "INTERRUPTED"
        finally:
            await self._finish_entry(entry, exit_reason)

    async def _wait_transition(self, entry: LocalSkillEntry) -> None:
        if entry.ready.is_set() or entry.cancel_event.is_set():
            return
        ready = asyncio.create_task(entry.ready.wait())
        cancel = asyncio.create_task(entry.cancel_event.wait())
        try:
            await asyncio.wait({ready, cancel}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (ready, cancel):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ready, cancel, return_exceptions=True)

    async def _collect_task(
        self, entry: LocalSkillEntry
    ) -> tuple[SkillExecutionResult | None, BaseException | None]:
        try:
            return await asyncio.shield(entry.task), None
        except asyncio.CancelledError as exc:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            return None, exc
        except Exception as exc:  # noqa: BLE001 - failure becomes typed tool result fact
            return None, exc

    async def _verify_commit_status(self, entry: LocalSkillEntry) -> str:
        try:
            return await verify_local_skill_commit(
                self._factory_provider(), entry.owner
            )
        except asyncio.CancelledError:
            return "UNKNOWN"
        except Exception as exc:  # noqa: BLE001 - unverifiable commit must preserve artifacts
            logger.warning(
                "local_skill_commit_verification_failed",
                extra={
                    "operation_id": str(entry.owner.operation_id),
                    "error_type": type(exc).__name__,
                },
            )
            return "UNKNOWN"

    def _record_commit_verification(self, entry: LocalSkillEntry, status: str) -> None:
        record_counter(
            LOCAL_SKILL_SUPERVISOR_METRIC,
            1,
            {"kind": "commit", "status": status},
        )
        logger.warning(
            "local_skill_commit_unverified" if status == "UNKNOWN"
            else "local_skill_commit_ack_lost_verified",
            extra={
                "operation_id": str(entry.owner.operation_id),
                "verification": status,
            },
        )

    async def _preserve_or_discard(
        self,
        entry: LocalSkillEntry,
        completion: LocalSkillCompletion | None,
    ) -> str:
        status = await self._verify_commit_status(entry)
        entry.committed = status == "COMMITTED"
        if status == "NOT_COMMITTED":
            await self._discard_entry_artifacts(entry, completion)
        else:
            self._record_commit_verification(entry, status)
        return status

    async def _complete_and_commit(
        self,
        entry: LocalSkillEntry,
        result: SkillExecutionResult | None,
        error: BaseException | None,
    ) -> str:
        factory = self._factory_provider()
        entry.completing = True
        completion: LocalSkillCompletion | None = None
        exit_reason = "FAILED"
        try:
            completion = await entry.complete(entry, result, error)
            exit_reason = completion.exit_reason
            if entry.cancel_reason is not None:
                status = await self._preserve_or_discard(entry, completion)
                return exit_reason if status == "COMMITTED" else entry.cancel_reason
            await commit_local_skill_result(
                factory,
                entry.owner,
                completion.completed,
                preview=completion.preview,
                artifact_id=completion.artifact_id,
                trust_facts=completion.trust_facts,
            )
            entry.committed = True
            return exit_reason
        except (asyncio.CancelledError, LocalSkillFenceRejected) as exc:
            if await self._preserve_or_discard(entry, completion) == "COMMITTED":
                return exit_reason
            if isinstance(exc, asyncio.CancelledError):
                entry.mark_cancel("SHUTDOWN")
                raise
            entry.mark_cancel("LEASE_LOST")
            return "LEASE_LOST"
        except Exception as exc:  # noqa: BLE001 - visible fallback so the Run is not stranded
            logger.exception(
                "local_skill_result_commit_failed",
                extra={
                    "operation_id": str(entry.owner.operation_id),
                    "error_type": type(exc).__name__,
                },
            )
            status = await self._preserve_or_discard(entry, completion)
            if status == "COMMITTED":
                return exit_reason
            if status == "UNKNOWN":
                return "FAILED"
            await self._commit_fallback(entry)
            return "FAILED"

    async def _discard_entry_artifacts(
        self,
        entry: LocalSkillEntry,
        completion: LocalSkillCompletion | None = None,
    ) -> None:
        if entry.owner.run_id is None:
            return
        execution_id = entry.execution_id
        artifact_ids: tuple[UUID, ...] = ()
        if completion is not None:
            artifact_ids = completion.artifact_ids
            trust_execution = completion.trust_facts.get("execution_id")
            if isinstance(trust_execution, str) and trust_execution:
                execution_id = trust_execution
        await discard_local_completion_artifacts(
            self._factory_provider,
            process_settings().artifact_root,
            tenant_id=entry.owner.tenant_id,
            run_id=entry.owner.run_id,
            artifact_ids=artifact_ids,
            execution_id=execution_id,
            tool_call_id=entry.call_id,
        )

    async def _commit_fallback(self, entry: LocalSkillEntry) -> None:
        try:
            await commit_local_skill_result(
                self._factory_provider(),
                entry.owner,
                interrupted_result(entry.call_id, entry.tool_name),
            )
            entry.committed = True
        except Exception as exc:  # noqa: BLE001 - lease expiry recovery remains the safety net
            logger.warning(
                "local_skill_fallback_commit_failed",
                extra={
                    "operation_id": str(entry.owner.operation_id),
                    "error_type": type(exc).__name__,
                },
            )

    async def _finish_entry(self, entry: LocalSkillEntry, exit_reason: str) -> None:
        self._entries.pop(entry.owner.operation_id, None)
        self._batcher.unregister(entry.owner.operation_id)
        if entry.stop_timer is not None:
            entry.stop_timer.cancel()
        record_local_skill_wait("EXITED", entry.cancel_reason or exit_reason)
        if not entry.task.done() and not entry.task.cancelling():
            entry.cancel_event.set()
            entry.task.cancel()
        cleanup = asyncio.create_task(self._release_after_exit(entry))
        self._cleanup.add(cleanup)
        cleanup.add_done_callback(self._cleanup.discard)
        _, pending = await asyncio.wait({cleanup}, timeout=self._close_timeout_sec)
        if pending:
            logger.error(
                "local_skill_task_stop_timeout", extra={"operation_id": str(entry.owner.operation_id)}
            )

    async def _release_after_exit(self, entry: LocalSkillEntry) -> None:
        # The cleanup task retains both holds even if the drive is cancelled during shutdown.
        await asyncio.gather(entry.task, return_exceptions=True)
        try:
            if entry.committed:
                return
            await asyncio.wait_for(
                record_local_skill_aborted(self._factory_provider(), entry.owner),
                timeout=self._close_timeout_sec,
            )
        except Exception as exc:
            logger.warning("local_skill_aborted_audit_failed", extra={"error_type": type(exc).__name__})
        finally:
            try:
                await entry.release()
            except Exception:
                logger.exception("local_skill_release_failed")

    async def close(self) -> None:
        self._closing = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._close_timeout_sec
        drives = set(self._cleanup)
        for entry in tuple(self._entries.values()):
            entry.mark_cancel("SHUTDOWN")
            if entry.drive is not None:
                drives.add(entry.drive)
        drives.add(asyncio.create_task(self._batcher.aclose()))
        _, pending = await asyncio.wait(drives, timeout=max(0, deadline - loop.time()))
        for entry in tuple(self._entries.values()):
            if entry.drive in pending and entry.drive is not None:
                entry.drive.cancel()
        if pending or self._cleanup:
            logger.error("local_skill_close_timeout", extra={"pending": len(pending)})
            raise TimeoutError("local skill executions did not stop within close budget")


_SUPERVISORS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, LocalSkillSupervisor] = (
    weakref.WeakKeyDictionary()
)


def local_skill_supervisor() -> LocalSkillSupervisor:
    loop = asyncio.get_running_loop()
    supervisor = _SUPERVISORS.get(loop)
    if supervisor is None:
        supervisor = LocalSkillSupervisor()
        _SUPERVISORS[loop] = supervisor
    return supervisor


async def close_local_skill_supervisor() -> None:
    loop = asyncio.get_running_loop()
    supervisor = _SUPERVISORS.pop(loop, None)
    if supervisor is not None:
        await supervisor.close()
