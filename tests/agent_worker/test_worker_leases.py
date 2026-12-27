"""claim / heartbeat / reclaim 的租约语义（E-01 / B-111 / RULE-worker-001）。

真实边界：双 Worker → 真实 PostgreSQL 行锁与 CAS。不 mock 数据库。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_worker.application import terminal_tasks
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_agent_worker.metrics import (
    TASK_FAILURE_EVIDENCE_DEGRADED_METRIC,
    TASK_LEASE_EXPIRED_METRIC,
    value,
)
from muad_agent_worker.worker import service as worker_service
from muad_agent_worker.worker.claimer import TaskClaimer
from muad_agent_worker.worker.execution_outcomes import (
    TASK_RESULT_UNVERIFIED,
    OutcomeKind,
    TaskOutcome,
)
from muad_agent_worker.worker.service import TASK_ATTEMPTS_EXHAUSTED, WorkerLoop
from muad_common import SharedSettings

from agent_worker.conftest import TenantContext
from agent_worker.helpers import fetch_events, fetch_task, persist_task, retry_safe_snapshot


def _now() -> datetime:
    return datetime.now(UTC)


async def _status(tenant: TenantContext, task_id: uuid.UUID) -> dict[str, Any]:
    async with tenant.session_factory() as session:
        row = (
            await session.execute(
                sa.select(
                    TaskExecution.status,
                    TaskExecution.lease_owner,
                    TaskExecution.lease_until,
                    TaskExecution.attempt,
                    TaskExecution.error_code,
                ).where(TaskExecution.id == task_id)
            )
        ).one()
    return {
        "status": row[0],
        "lease_owner": row[1],
        "lease_until": row[2],
        "attempt": row[3],
        "error_code": row[4],
    }


async def test_only_one_worker_holds_the_lease(tenant: TenantContext) -> None:
    """两个 Worker 并发 claim 同一 Task，只有一个拿到租约。"""
    task = await persist_task(tenant)
    claimer = TaskClaimer(tenant.session_factory, tenant.settings)

    results = await asyncio.gather(
        claimer.claim_one("worker-a"),
        claimer.claim_one("worker-b"),
        return_exceptions=True,
    )

    claimed = [item for item in results if isinstance(item, TaskExecution)]
    assert len(claimed) == 1, f"同一 Task 被 {len(claimed)} 个 Worker 同时持有"
    state = await _status(tenant, task.id)
    assert state["status"] == "RUNNING"
    assert state["lease_owner"] in {"worker-a", "worker-b"}


async def test_not_before_and_cancelled_are_not_claimable(tenant: TenantContext) -> None:
    """未到 not_before、已请求取消的 Task 都不可 claim。"""
    claimer = TaskClaimer(tenant.session_factory, tenant.settings)
    future = await persist_task(tenant, not_before=_now() + timedelta(hours=1))
    cancelled = await persist_task(tenant, cancel_requested=True)

    assert await claimer.claim_one("worker-a") is None
    assert (await _status(tenant, future.id))["status"] == "QUEUED"
    assert (await _status(tenant, cancelled.id))["status"] == "QUEUED"


async def test_waiting_tasks_are_not_reclaimed(tenant: TenantContext) -> None:
    """WAITING_EXTERNAL 是主动让出 lease，不该被 reclaim 抢回。"""
    waiting = await persist_task(
        tenant,
        status="WAITING_EXTERNAL",
        wait_kind="EXTERNAL_POLL",
        lease_owner=None,
        lease_until=None,
        not_before=_now() + timedelta(hours=1),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")

    reclaimed = await worker.reclaim_expired()

    assert reclaimed == 0
    assert (await _status(tenant, waiting.id))["status"] == "WAITING_EXTERNAL"


async def test_reclaim_preserves_attempt_and_clears_lease(tenant: TenantContext) -> None:
    """crash 的 RUNNING Task 被回收：attempt 保留，lease 清空，可再次 claim。"""
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=2,
        lease_owner="dead-worker",
        lease_until=_now() - timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")

    reclaimed = await worker.reclaim_expired()

    assert reclaimed == 1
    state = await _status(tenant, task.id)
    assert state["status"] == "QUEUED"
    assert state["attempt"] == 2, "reclaim 不应重置 attempt"
    assert state["lease_owner"] is None

    claimer = TaskClaimer(tenant.session_factory, tenant.settings)
    # 回收带退避（评审 #13）：attempt=2 ⇒ 5 * 2**1 = 10s 之后才可再领。
    re_claimed = await claimer.claim_one("worker-b", now=_now() + timedelta(seconds=11))
    assert re_claimed is not None and re_claimed.id == task.id
    assert (await _status(tenant, task.id))["lease_owner"] == "worker-b"


async def test_reclaimed_task_rejects_previous_owner(tenant: TenantContext) -> None:
    """被回收后，旧持有者不能再写终态。"""
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="worker-a",
        lease_until=_now() - timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker_a = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    await worker_a.reclaim_expired()

    claimed = await TaskClaimer(tenant.session_factory, tenant.settings).claim_one(
        "worker-b", now=_now() + timedelta(seconds=11)
    )
    assert claimed is not None and claimed.id == task.id

    # worker-a 拿着过期的内存对象尝试写完成
    await worker_a._handle_success(task, {"ok": True}, now=_now())

    state = await _status(tenant, task.id)
    assert state["status"] == "RUNNING", "旧持有者覆写了新持有者的 Task"
    assert state["lease_owner"] == "worker-b"


class _ExpireLeaseDuringExecution:
    """执行期间让租约过期（模拟心跳没能续上），随后正常返回结果。"""

    def __init__(self, tenant: TenantContext) -> None:
        self._tenant = tenant

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        async with self._tenant.session_factory() as session:
            await session.execute(
                sa.update(TaskExecution)
                .where(TaskExecution.id == task.id)
                .values(lease_until=_now() - timedelta(minutes=1))
            )
            await session.commit()
        return {"ok": True}


async def test_expired_lease_owner_cannot_write_terminal_state(
    tenant: TenantContext,
) -> None:
    """失约（lease 已过期但尚未被回收）的 Worker 不能写终态。"""
    await persist_task(tenant)
    worker = WorkerLoop(
        tenant.session_factory,
        tenant.settings,
        executor=_ExpireLeaseDuringExecution(tenant),
        instance_id="worker-a",
    )

    task_id = await worker.run_once()

    assert task_id is not None
    state = await _status(tenant, task_id)
    assert state["status"] == "RUNNING", "租约失效后仍写入了终态"
    assert state["lease_owner"] == "worker-a"


async def test_e01_crash_recovery_across_instances(tenant: TenantContext) -> None:
    """E-01：Worker crash 失约后由另一实例接管，attempt 保留且旧持有者不能覆写。"""
    task = await persist_task(tenant, execution_snapshot_json=retry_safe_snapshot())
    crashed = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    claimed = await crashed._claimer.claim_one("worker-a")
    assert claimed is not None and claimed.id == task.id
    assert (await _status(tenant, task.id))["attempt"] == 1

    # a 失约（心跳断了），b 回收并接管
    async with tenant.session_factory() as session:
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(lease_until=_now() - timedelta(minutes=1))
        )
        await session.commit()
    supervisor = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-b")
    assert await supervisor.reclaim_expired() == 1

    # 回收带退避（评审 #13）：attempt=1 ⇒ 5 * 2**0 = 5s。
    re_claimed = await supervisor._claimer.claim_one("worker-b", now=_now() + timedelta(seconds=6))
    assert re_claimed is not None and re_claimed.id == task.id
    state = await _status(tenant, task.id)
    assert state["attempt"] == 2, "重试计数必须跨实例保留"
    assert state["lease_owner"] == "worker-b"

    # 旧持有者拿着过期结果尝试写完成 —— 必须失败
    await crashed._handle_success(task, {"stale": True}, now=_now())
    state = await _status(tenant, task.id)
    assert state["status"] == "RUNNING"
    async with tenant.session_factory() as session:
        result = (
            await session.execute(
                sa.text("SELECT result_json FROM task.task_execution WHERE id = :id"),
                {"id": task.id},
            )
        ).scalar()
    assert result is None, "旧持有者的过期结果被写了进去"

    # 新持有者正常完成
    await supervisor._handle_success(re_claimed, {"fresh": True}, now=_now())
    state = await _status(tenant, task.id)
    assert state["status"] == "COMPLETED"


# ---------------------------------------------------- 评审回归（2026-10-06）


async def test_expired_lease_cannot_be_renewed(tenant: TenantContext) -> None:
    """已经失约的实例不能靠心跳把执行权续到未来（评审 #2）。

    续租条件此前只看 status/owner、不看 `lease_until`：进程或 DB 卡顿超过租期之后，一次
    心跳就能"复活"已经失效的租约，让旧执行的结果随后通过终态 CAS 写成 COMPLETED。
    """
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_until=_now() - timedelta(minutes=1),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")

    renewal = await worker._renew_lease(task.id, lease_epoch=task.lease_epoch)

    assert renewal.owned is False, "过期租约不得被续租"
    assert (await _status(tenant, task.id))["lease_until"] < _now(), "续租把失效的执行权写回了未来"


async def test_reclaim_gives_up_after_max_attempts(tenant: TenantContext) -> None:
    """回收也要过重试预算：预算耗尽的崩溃任务终态失败，不再无限重启（评审 #13）。

    此前 reclaim 无条件把行置回 QUEUED，而 claim 只递增 attempt、从不看上限——一个反复崩溃
    的任务可以在 deadline 之前无限重启，反复触发外部副作用。
    """
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        max_attempts=1,
        lease_owner="dead-worker",
        lease_until=_now() - timedelta(minutes=1),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-b")
    expired_before = value(TASK_LEASE_EXPIRED_METRIC)

    assert await worker.reclaim_expired() == 0, "预算耗尽的行不再回队列"

    assert value(TASK_LEASE_EXPIRED_METRIC) == expired_before + 1, (
        "预算耗尽而终态失败的也是一条被观察到的过期租约，不能从指标面消失"
    )
    state = await _status(tenant, task.id)
    assert state["status"] == "FAILED"
    assert state["error_code"] == TASK_ATTEMPTS_EXHAUSTED
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["FAILED"]


async def test_reclaim_backs_off_before_the_row_is_claimable_again(
    tenant: TenantContext,
) -> None:
    """回收带退避：反复崩溃的任务不会被立刻再次领走（评审 #13）。"""
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=2,
        lease_owner="dead-worker",
        lease_until=_now() - timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-b")
    assert await worker.reclaim_expired() == 1
    state = await _status(tenant, task.id)
    assert state["status"] == "QUEUED"
    assert state["attempt"] == 2, "回收不重置 attempt"

    claimer = TaskClaimer(tenant.session_factory, tenant.settings)
    assert await claimer.claim_one("worker-b") is None, "退避期内不得再领"
    assert (
        await claimer.claim_one("worker-b", now=_now() + timedelta(seconds=11))
    ) is not None, "退避过后应能重领"


class _BlockingExecutor:
    """一直不返回的执行器，直到被取消——模拟「心跳死了，但 Skill 还在跑」。"""

    def __init__(self) -> None:
        self.stopped = False

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            self.stopped = True
            raise
        return {"status": "SUCCEEDED", "result": {"ok": True}}


async def test_heartbeat_failure_stops_the_local_execution(
    tenant: TenantContext, monkeypatch: Any
) -> None:
    """心跳退出就必须叫停本地执行（评审 #3）。

    此前 `run_once` 只 `await execution`，心跳任务因 DB 错误死掉没人管：执行器继续跑完并
    产生外部副作用，直到 `_stop_heartbeat` 才把异常读出来——而终态 CAS 拦得住写库，
    拦不住已经发生的事。
    """
    monkeypatch.setattr(worker_service, "HEARTBEAT_RENEW_RETRY_SEC", 0.01)
    task = await persist_task(tenant, execution_snapshot_json=retry_safe_snapshot())
    executor = _BlockingExecutor()
    settings = SharedSettings(
        task_heartbeat_sec=1, task_cancel_check_sec=1, worker_poll_interval_sec=1
    )
    worker = WorkerLoop(
        tenant.session_factory, settings, executor=executor, instance_id="worker-a"
    )

    async def failing_batch(*args: Any, **kwargs: Any) -> dict[Any, Any]:
        raise RuntimeError("database is down")

    async def failing_renew(task_id: uuid.UUID, *, lease_epoch: int) -> tuple[bool, bool]:
        raise RuntimeError("database is down")

    monkeypatch.setattr(worker_service, "renew_tasks_batch", failing_batch)
    monkeypatch.setattr(worker, "_renew_lease", failing_renew)

    assert await worker.run_once() == task.id

    assert executor.stopped is True, "租约失联后本地执行仍在跑"
    state = await _status(tenant, task.id)
    assert state["status"] == "QUEUED", "失联应按可重试失败退回队列，而不是留在 RUNNING"


async def test_first_claim_writes_started_at_and_reclaim_keeps_it(tenant: TenantContext) -> None:
    """`started_at` 只在首次领取时写一次：reclaim 回队列与再次领取都不得清空它。

    "未开始"的判据是 `started_at IS NULL`（B-12 / S-06：更新时只取消未开始的旧执行），
    所以 reclaim 把 RUNNING 退回 QUEUED 之后，这条执行仍然算"已开始"。
    """
    task = await persist_task(tenant, execution_snapshot_json=retry_safe_snapshot())
    claimer = TaskClaimer(tenant.session_factory, tenant.settings)

    first = await claimer.claim_one("worker-a")
    assert first is not None and first.id == task.id
    started_at = (await fetch_task(tenant, task.id)).started_at
    assert started_at is not None, "首次领取必须写 started_at"
    assert (await fetch_task(tenant, task.id)).lease_epoch == 1

    async with tenant.session_factory() as session:
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(lease_until=_now() - timedelta(minutes=1))
        )
        await session.commit()
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-b")
    assert await worker.reclaim_expired() == 1
    assert (await fetch_task(tenant, task.id)).status == "QUEUED"
    assert (await fetch_task(tenant, task.id)).started_at == started_at, "reclaim 不得清空 started_at"

    again = await claimer.claim_one("worker-b", now=_now() + timedelta(seconds=11))
    assert again is not None
    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.started_at == started_at, "再次领取不得改写 started_at"
    assert refreshed.attempt == 2, "reclaim 后的再次领取是真实重试"
    assert refreshed.resume_count == 0
    assert refreshed.lease_epoch == 2, "每次领取都推进 epoch（旧结果被 fence 掉）"


async def test_wait_resume_counts_resume_not_attempt(tenant: TenantContext) -> None:
    """EXTERNAL 续接只计 `resume_count` 与 `last_resume_reason`，不消耗重试预算。

    Human 续接不再由 claim 从 `WAITING_HUMAN` 直接起跑（等待人工没有定时唤醒源）：
    回答事务把执行改回 QUEUED 并留下一次性标记，claim 消费标记时同样不消耗 attempt。
    这条路径由 `tests/agent_worker/test_scheduled_v2_human.py` 覆盖。
    """
    started = _now() - timedelta(minutes=30)
    external = await persist_task(
        tenant,
        status="WAITING_EXTERNAL",
        wait_kind="EXTERNAL_POLL",
        wait_payload_json={"external_ref": {"external_task_id": "ext-7"}},
        not_before=_now() - timedelta(minutes=1),
        started_at=started,
        attempt=1,
    )
    claimer = TaskClaimer(tenant.session_factory, tenant.settings)

    resumed_external = await claimer.claim_one("worker-a")
    assert resumed_external is not None and resumed_external.id == external.id
    state = await fetch_task(tenant, external.id)
    assert state.status == "RUNNING"
    assert state.attempt == 1, "外部等待续接不是重试"
    assert state.resume_count == 1
    assert state.last_resume_reason == "EXTERNAL"
    assert state.started_at == started, "续接不得清空 started_at"
    assert state.wait_kind is None, "RUNNING 不再是等待态"
    assert state.wait_payload_json == {"external_ref": {"external_task_id": "ext-7"}}, (
        "external_ref 要留给执行器做轮询续接"
    )

    human = await persist_task(
        tenant,
        status="WAITING_HUMAN",
        not_before=_now() - timedelta(minutes=1),
        started_at=started,
        attempt=2,
    )
    assert await claimer.claim_one("worker-b") is None, (
        "等待人工不是定时唤醒：到期也不得被 claim 起跑（否则等于凭空回答）"
    )
    state = await fetch_task(tenant, human.id)
    assert state.status == "WAITING_HUMAN"
    assert state.attempt == 2 and state.resume_count == 0


async def test_stale_epoch_cannot_complete_after_the_wait_resumes(tenant: TenantContext) -> None:
    """等待续接也推进 epoch：上一轮的过期结果不得写进续接后的执行。"""
    now = _now()
    task = await persist_task(
        tenant,
        status="WAITING_EXTERNAL",
        wait_kind="EXTERNAL_POLL",
        wait_payload_json={"external_ref": {"external_task_id": "ext-1"}},
        not_before=now - timedelta(minutes=1),
        attempt=1,
    )
    claimer = TaskClaimer(tenant.session_factory, tenant.settings)
    stale = await claimer.claim_one("worker-a")
    assert stale is not None

    # 执行器再次进入外部等待（同一 epoch），随后由另一个 Worker 续接。
    async with tenant.session_factory() as session:
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(
                status="WAITING_EXTERNAL",
                wait_kind="EXTERNAL_POLL",
                wait_payload_json={"external_ref": {"external_task_id": "ext-1"}},
                not_before=_now() - timedelta(minutes=1),
                lease_owner=None,
                lease_until=None,
            )
        )
        await session.commit()
    resumed = await claimer.claim_one("worker-b")
    assert resumed is not None and resumed.id == task.id
    assert resumed.lease_epoch == stale.lease_epoch + 1

    worker_b = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-b")
    await worker_b._handle_success(stale, {"stale": True}, now=_now())

    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "RUNNING", "旧 epoch 的结果写了进去"
    assert refreshed.result_json is None


async def test_reclaim_does_not_replay_a_non_retryable_side_effect(tenant: TenantContext) -> None:
    """崩溃回收不得重放不可重试的副作用：非重试安全的快照落 `TASK_RESULT_UNVERIFIED`。"""
    from muad_agent_worker.worker.execution_outcomes import TASK_RESULT_UNVERIFIED

    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="dead-worker",
        lease_until=_now() - timedelta(minutes=1),
        execution_snapshot_json={"schema_version": 4, "budget": {"retry_safety": "NON_RETRYABLE"}},
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-b")

    assert await worker.reclaim_expired() == 0, "不可重试的崩溃尝试不得回到队列"

    state = await _status(tenant, task.id)
    assert state["status"] == "FAILED"
    assert state["error_code"] == TASK_RESULT_UNVERIFIED
    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    assert failed.payload_json["error_code"] == TASK_RESULT_UNVERIFIED
    assert failed.payload_json["error_message"]


async def test_failed_outcome_persists_evidence_in_same_terminal_event(
    tenant: TenantContext,
) -> None:
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=0,
        lease_until=_now() + timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    outcome = TaskOutcome(
        kind=OutcomeKind.RETRYABLE_FAILURE,
        error_code="SKILL_OUTPUT_CONTRACT_VIOLATION",
        error_message="skill exited 3 without envelope",
        retryable=False,
        evidence_preview="stderr: missing failure envelope",
        output_truncated=True,
        failure_layer="CONTENT",
        exit_code=3,
    )

    await worker._handle_outcome(task, outcome, now=_now())

    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    payload = failed.payload_json
    assert payload["error_code"] == "SKILL_OUTPUT_CONTRACT_VIOLATION"
    assert payload["failure_layer"] == "CONTENT"
    assert payload["exit_code"] == 3
    assert payload["output_truncated"] is True
    assert payload["evidence_preview"] == "stderr: missing failure envelope"
    assert "without envelope" in payload["error_message"]


async def test_non_retryable_outcome_keeps_source_error_code_in_event(
    tenant: TenantContext,
) -> None:
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=0,
        lease_until=_now() + timedelta(minutes=1),
        execution_snapshot_json={
            "schema_version": 4,
            "budget": {"retry_safety": "NON_RETRYABLE"},
        },
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    outcome = TaskOutcome(
        kind=OutcomeKind.RETRYABLE_FAILURE,
        error_code="SKILL_EXECUTION_FAILED",
        error_message="upstream response lost",
        retryable=True,
        evidence_preview="cursor=abc",
        failure_layer="TOOL",
        exit_code=1,
    )

    await worker._handle_outcome(task, outcome, now=_now())

    state = await _status(tenant, task.id)
    assert state["status"] == "FAILED"
    assert state["error_code"] == TASK_RESULT_UNVERIFIED
    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    assert failed.payload_json["error_code"] == TASK_RESULT_UNVERIFIED
    assert failed.payload_json["source_error_code"] == "SKILL_EXECUTION_FAILED"
    assert failed.payload_json["evidence_preview"] == "cursor=abc"


async def test_evidence_build_failure_degrades_without_failing_terminal(
    tenant: TenantContext, monkeypatch: Any
) -> None:
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=0,
        lease_until=_now() + timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    before = value(TASK_FAILURE_EVIDENCE_DEGRADED_METRIC)

    def fail_preview(_value: str) -> str:
        raise RuntimeError("redaction failed")

    monkeypatch.setattr(terminal_tasks, "bounded_preview", fail_preview)
    outcome = TaskOutcome(
        kind=OutcomeKind.RETRYABLE_FAILURE,
        error_code="SKILL_EXECUTION_FAILED",
        error_message="failed with secret",
        retryable=False,
        evidence_preview="stderr: secret",
        failure_layer="CONTENT",
        exit_code=2,
    )

    await worker._handle_outcome(task, outcome, now=_now())

    state = await _status(tenant, task.id)
    assert state["status"] == "FAILED"
    assert value(TASK_FAILURE_EVIDENCE_DEGRADED_METRIC) == before + 1
    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    assert failed.payload_json["error_code"] == "SKILL_EXECUTION_FAILED"
    assert "evidence_preview" not in failed.payload_json


async def test_failed_outcome_bounds_and_redacts_evidence_preview(tenant: TenantContext) -> None:
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=0,
        lease_until=_now() + timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    outcome = TaskOutcome(
        kind=OutcomeKind.RETRYABLE_FAILURE,
        error_code="SKILL_EXECUTION_FAILED",
        error_message="Authorization: Bearer secret-token",
        retryable=False,
        evidence_preview="Authorization: Bearer secret-token\n" + "x" * 5000,
        failure_layer="CONTENT",
        exit_code=1,
    )

    await worker._handle_outcome(task, outcome, now=_now())

    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    preview = failed.payload_json["evidence_preview"]
    assert "secret-token" not in preview
    assert len(preview) < 3000
    assert "Authorization: Bearer secret-token" not in failed.payload_json["error_message"]


async def _wait_for_task_lock_waiter(tenant: TenantContext, *, holder_pid: int) -> None:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        async with tenant.session_factory() as probe:
            pid = await probe.scalar(
                sa.text(
                    "SELECT pid FROM pg_stat_activity"
                    " WHERE datname = current_database() AND pid <> :holder"
                    " AND wait_event_type = 'Lock'"
                    " AND :holder = ANY(pg_blocking_pids(pid)) LIMIT 1"
                ),
                {"holder": holder_pid},
            )
        if pid is not None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("_renew_lease 从未在 Task 行锁上等待")


async def test_worker_renew_lock_wait_does_not_revive_expired_lease(
    tenant: TenantContext,
) -> None:
    """BTR-21：A 持锁 -> B 在租约有效时续租并等待 -> PG 时间跨过租约 -> A 释放 -> B 失约。"""
    lease_until = _now() + timedelta(seconds=1)
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=1,
        lease_until=lease_until,
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    async with tenant.session_factory() as holder:
        transaction = await holder.begin()
        holder_pid = await holder.scalar(sa.text("SELECT pg_backend_pid()"))
        await holder.execute(
            sa.text("SELECT id FROM task.task_execution WHERE id = :id FOR UPDATE"),
            {"id": task.id},
        )
        renewal_task = asyncio.create_task(
            worker._renew_lease(task.id, lease_epoch=1)
        )
        try:
            await _wait_for_task_lock_waiter(tenant, holder_pid=int(holder_pid))
            assert not renewal_task.done(), "B 必须在 A 释放锁前保持等待"
            while _now() <= lease_until + timedelta(milliseconds=100):
                await asyncio.sleep(0.05)
            await transaction.rollback()
            renewal = await renewal_task
        finally:
            if transaction.is_active:
                await transaction.rollback()
            if not renewal_task.done():
                renewal_task.cancel()

    assert renewal.owned is False
    stored = await fetch_task(tenant, task.id)
    assert stored.lease_until == lease_until, "过期后不得续租或改写租约字段"


async def test_contract_violation_evidence_export_chain(tenant: TenantContext) -> None:
    from muad_agent_worker.worker.execution_outcomes import interpret_execution

    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=0,
        lease_until=_now() + timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    outcome = interpret_execution(
        {
            "status": "FAILED",
            "stderr": "Traceback (most recent call last):\nKeyError: 'push_config'\n",
            "stdout": "",
            "result": None,
            "exit_code": 2,
        },
        now=_now(),
    )
    assert outcome.error_code == "SKILL_OUTPUT_CONTRACT_VIOLATION"

    await worker._handle_outcome(task, outcome, now=_now())

    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    payload = failed.payload_json
    assert payload["error_code"] == "SKILL_OUTPUT_CONTRACT_VIOLATION"
    assert payload["failure_layer"] == "CONTENT"
    assert payload["exit_code"] == 2
    assert "KeyError" in payload["evidence_preview"]


async def test_worker_renew_lock_wait_under_alternate_plan_respects_expiry(
    tenant: TenantContext,
) -> None:
    for rejected_by in ("lease", "deadline"):
        pg = await _now_pg(tenant)
        lease_until = pg + timedelta(seconds=30 if rejected_by == "deadline" else 1)
        deadline_at = pg + timedelta(seconds=1 if rejected_by == "deadline" else 30)
        task = await persist_task(
            tenant,
            status="RUNNING",
            attempt=1,
            lease_owner="worker-a",
            lease_epoch=1,
            lease_until=lease_until,
            deadline_at=deadline_at,
        )
        worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
        expiry = deadline_at if rejected_by == "deadline" else lease_until

        def force_hash_plan(_session: object, _transaction: object, connection: object) -> None:
            connection.execute(sa.text("SET LOCAL enable_nestloop = off"))  # type: ignore[attr-defined]
            connection.execute(sa.text("SET LOCAL enable_mergejoin = off"))  # type: ignore[attr-defined]

        sa.event.listen(sa.orm.Session, "after_begin", force_hash_plan)
        try:
            async with tenant.session_factory() as holder:
                transaction = await holder.begin()
                holder_pid = await holder.scalar(sa.text("SELECT pg_backend_pid()"))
                await holder.execute(
                    sa.text("SELECT id FROM task.task_execution WHERE id = :id FOR UPDATE"),
                    {"id": task.id},
                )
                renewal_task = asyncio.create_task(
                    worker._renew_lease(task.id, lease_epoch=1)
                )
                try:
                    await _wait_for_task_lock_waiter(tenant, holder_pid=int(holder_pid))
                    assert not renewal_task.done()
                    while await _now_pg(tenant) <= expiry:
                        await asyncio.sleep(0.05)
                    await transaction.rollback()
                    renewal = await renewal_task
                finally:
                    if transaction.is_active:
                        await transaction.rollback()
                    if not renewal_task.done():
                        renewal_task.cancel()
        finally:
            sa.event.remove(sa.orm.Session, "after_begin", force_hash_plan)

        assert renewal.owned is False
        assert renewal.expired is (rejected_by == "deadline")
        stored = await fetch_task(tenant, task.id)
        assert stored.lease_until == lease_until, "锁等待跨过期/期限后不得续租"


async def _now_pg(tenant: TenantContext) -> datetime:
    async with tenant.session_factory() as session:
        value = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert isinstance(value, datetime)
    return value


async def test_worker_evidence_redacts_secrets_through_pg_and_console_export(
    tenant: TenantContext,
) -> None:
    import json

    from muad_agent_worker.worker.execution_outcomes import interpret_execution
    from muad_console_platform.application.execution_diagnosis import build_diagnosis
    from muad_console_platform.application.execution_export_render import (
        render_failures_csv,
        render_json,
        render_markdown,
    )
    from muad_console_platform.application.execution_export_view import build_report
    from muad_console_platform.infrastructure.repositories.execution_export_repository import (
        ExecutionExportBundle,
        ExportSection,
    )

    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=0,
        lease_until=_now() + timedelta(minutes=1),
        execution_snapshot_json=retry_safe_snapshot(),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    secrets = (
        "DUMMY_JSON",
        "DUMMY_AUTH",
        "SAFE_FIRST",
        "COOKIE_SECOND",
        "TRUNCATED_CANARY",
        "PEM_PRIVATE_BODY",
    )
    stderr = (
        '{"authToken":"DUMMY_AUTH"}\n'
        'KeyError: "access_token":"DUMMY_JSON"\n'
        "request Cookie: first=SAFE_FIRST; second=COOKIE_SECOND\n"
        '{"api_key":"TRUNCATED_CANARY\n'
        "-----BEGIN PRIVATE KEY-----\nPEM_PRIVATE_BODY\n-----END PRIVATE KEY-----\n"
    )
    outcome = interpret_execution(
        {
            "status": "FAILED",
            "stderr": stderr,
            "stdout": "",
            "result": None,
            "exit_code": 2,
        },
        now=_now(),
    )
    await worker._handle_outcome(task, outcome, now=_now())

    events = await fetch_events(tenant, task.id)
    failed = next(event for event in events if event.event_type == "FAILED")
    raw_db = json.dumps(failed.payload_json)
    for secret in secrets:
        assert secret not in raw_db, f"敏感字段进入 PostgreSQL TaskEvent: {secret}"

    rows = tuple(
        {
            "id": event.id,
            "entity_id": event.entity_id,
            "entity_type": event.entity_type,
            "seq": event.seq,
            "event_type": event.event_type,
            "payload_json": event.payload_json,
            "create_time": event.create_time.isoformat(),
        }
        for event in events
    )
    record = {
        "id": str(task.id),
        "source_run_id": None,
        "status": "FAILED",
        "error_code": "SKILL_EXECUTION_FAILED",
        "error_message": "failed",
        "finished_at": _now().isoformat(),
        "execution_snapshot_json": {},
        "snapshot_hash": "sha256:" + "a" * 64,
    }
    bundle = ExecutionExportBundle(
        kind="TASK",
        record=record,
        sections={
            "task.task_execution": ExportSection(status="ok", rows=(record,)),
            "task.task_event": ExportSection(status="ok", rows=rows),
        },
        database_snapshot={"snapshot_time": _now().isoformat()},
    )
    report = build_report(bundle, build_diagnosis(bundle))
    exported = "\n".join(
        [
            render_json(report).decode("utf-8"),
            render_markdown(report),
            render_failures_csv(report),
        ]
    )
    for secret in secrets:
        assert secret not in exported, f"敏感字段进入 Console 导出: {secret}"


async def test_worker_terminal_lock_wait_does_not_commit_after_lease_or_deadline_expiry(
    tenant: TenantContext,
) -> None:
    for rejected_by in ("lease", "deadline"):
        pg = await _now_pg(tenant)
        lease_until = pg + timedelta(seconds=30 if rejected_by == "deadline" else 1)
        deadline_at = pg + timedelta(seconds=1 if rejected_by == "deadline" else 30)
        task = await persist_task(
            tenant,
            status="RUNNING",
            attempt=1,
            lease_owner="worker-a",
            lease_epoch=1,
            lease_until=lease_until,
            deadline_at=deadline_at,
        )
        worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
        expiry = deadline_at if rejected_by == "deadline" else lease_until
        async with tenant.session_factory() as holder:
            transaction = await holder.begin()
            holder_pid = await holder.scalar(sa.text("SELECT pg_backend_pid()"))
            await holder.execute(
                sa.text("SELECT id FROM task.task_execution WHERE id = :id FOR UPDATE"),
                {"id": task.id},
            )
            completion = asyncio.create_task(
                worker._handle_success(task, {"ok": True}, now=None)
            )
            try:
                await _wait_for_task_lock_waiter(tenant, holder_pid=int(holder_pid))
                assert not completion.done()
                while await _now_pg(tenant) <= expiry:
                    await asyncio.sleep(0.05)
                await transaction.rollback()
                await completion
            finally:
                if transaction.is_active:
                    await transaction.rollback()
                if not completion.done():
                    completion.cancel()

        stored = await fetch_task(tenant, task.id)
        events = await fetch_events(tenant, task.id)
        assert stored.result_json is None
        if rejected_by == "lease":
            assert stored.status == "RUNNING" and stored.lease_owner == "worker-a"
            assert events == []
        else:
            assert stored.status == "FAILED" and stored.error_code == "TASK_DEADLINE_EXCEEDED"
            assert [item.event_type for item in events] == ["DEADLINE_EXCEEDED"]


@pytest.mark.parametrize("expired", ["lease", "deadline"])
async def test_worker_cas_lock_wait_does_not_update_after_expiry(
    tenant: TenantContext, expired: str,
) -> None:
    pg = await _now_pg(tenant)
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=1,
        lease_owner="worker-a",
        lease_epoch=1,
        lease_until=pg + timedelta(seconds=1 if expired == "lease" else 30),
        deadline_at=pg + timedelta(seconds=1 if expired == "deadline" else 30),
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    async with tenant.session_factory() as holder:
        transaction = await holder.begin()
        holder_pid = await holder.scalar(sa.text("SELECT pg_backend_pid()"))
        await holder.execute(
            sa.text("SELECT id FROM task.task_execution WHERE id = :id FOR UPDATE"),
            {"id": task.id},
        )

        async def update_after_lock() -> int:
            async with tenant.session_factory() as session, session.begin():
                return await worker._cas(
                    session,
                    task.id,
                    {"status": "QUEUED", "lease_owner": None, "lease_until": None},
                    moment=await _now_pg(tenant),
                    lease_epoch=1,
                    require_not_cancelled=True,
                )

        cas_task = asyncio.create_task(update_after_lock())
        try:
            await _wait_for_task_lock_waiter(tenant, holder_pid=int(holder_pid))
            assert not cas_task.done()
            while await _now_pg(tenant) <= pg + timedelta(seconds=1):
                await asyncio.sleep(0.05)
            await transaction.rollback()
            assert await cas_task == 0
        finally:
            if transaction.is_active:
                await transaction.rollback()
            if not cas_task.done():
                cas_task.cancel()

    stored = await fetch_task(tenant, task.id)
    assert stored.status == "RUNNING" and stored.lease_owner == "worker-a"


@pytest.mark.parametrize("cancelled", [True, False])
async def test_expired_wait_is_not_requeued_or_misclassified(
    tenant: TenantContext, cancelled: bool,
) -> None:
    pg = await _now_pg(tenant)
    task = await persist_task(
        tenant, status="RUNNING", attempt=1, lease_owner="worker-a", lease_epoch=1,
        lease_until=pg + timedelta(minutes=1), deadline_at=pg - timedelta(seconds=1),
        cancel_requested=cancelled,
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-a")
    await worker._wait(task, TaskOutcome(kind=OutcomeKind.WAITING), now=None)
    stored = await fetch_task(tenant, task.id)
    assert stored.status == ("CANCELLED" if cancelled else "FAILED")
    if not cancelled:
        assert stored.error_code == "TASK_DEADLINE_EXCEEDED"


@pytest.mark.parametrize(
    "loss", ["cancel_requested", "deadline_at", "lease_until", "lease_epoch", "lease_owner"],
)
async def test_original_execution_is_required_before_dispatch_and_reload(
    tenant: TenantContext, loss: str,
) -> None:
    from muad_agent_worker.application.agentic.cancellation import CancellationProbe
    from muad_agent_worker.application.execution_lease import ExecutionIdentity

    started: list[uuid.UUID] = []

    class Executor:
        async def execute(self, task: TaskExecution) -> dict[str, object]:
            started.append(task.id)
            return {"status": "SUCCEEDED", "result": {"ok": True}}

    await persist_task(tenant)
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=Executor(), instance_id="owner")
    task = await worker._claimer.claim_one("owner")
    assert task is not None and await worker._reload_task(task) is not None
    expired = await _now_pg(tenant) - timedelta(seconds=1)
    values = {
        "deadline_at": expired, "lease_until": expired, "lease_epoch": task.lease_epoch + 1,
        "lease_owner": "replacement", "cancel_requested": True,
    }
    async with tenant.session_factory() as session, session.begin():
        await session.execute(sa.update(TaskExecution).where(TaskExecution.id == task.id).values(
            {loss: values[loss]}
        ))
    async with CancellationProbe(tenant.session_factory, identity=ExecutionIdentity.from_task(task)) as probe:
        assert probe.is_cancelled()
    assert await worker._reload_task(task) is None
    assert not await worker._supervise_segment(task, now=None)
    await worker._handle_success(task, {"stale": True}, now=None)
    assert not started
    stored = await fetch_task(tenant, task.id)
    assert stored.result_json is None
    assert stored.status == {"cancel_requested": "CANCELLED", "deadline_at": "FAILED"}.get(loss, "RUNNING")
    if loss == "deadline_at":
        assert stored.error_code == "TASK_DEADLINE_EXCEEDED"
    if loss == "lease_epoch":
        assert stored.lease_epoch == task.lease_epoch + 1
    await worker.aclose()
