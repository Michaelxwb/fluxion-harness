"""WAITING / 重试 / 受保护的完成结果（B-113 / RULE-worker-001）。

真实边界：真实 Skill 执行结果 → Worker → 真实 PostgreSQL CAS。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_agent_worker.infrastructure.task_artifact_client import TaskArtifactClient
from muad_agent_worker.worker.execution_outcomes import (
    OutcomeKind,
    TaskOutcome,
    interpret_execution,
)
from muad_agent_worker.worker.executor import TaskExecutionError
from muad_agent_worker.worker.service import WorkerLoop
from muad_api import metrics
from muad_api.context import current_trace_id
from muad_contracts import MAX_TOOL_RESULT_BYTES, WaitKind
from muad_logging.context import get_log_context

from agent_worker.conftest import TenantContext
from agent_worker.helpers import fetch_events, fetch_task, persist_task, retry_safe_snapshot


def _now() -> datetime:
    return datetime.now(UTC)


class _ScriptedExecutor:
    """按脚本返回执行结果，模拟真实 Skill 的三种产出。"""

    def __init__(self, execution: dict[str, Any]) -> None:
        self.execution = execution
        self.calls = 0

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        self.calls += 1
        return self.execution


async def _row(tenant: TenantContext, task_id: uuid.UUID) -> dict[str, Any]:
    async with tenant.session_factory() as session:
        row = (
            await session.execute(
                sa.select(
                    TaskExecution.status,
                    TaskExecution.lease_owner,
                    TaskExecution.lease_until,
                    TaskExecution.not_before,
                    TaskExecution.wait_kind,
                    TaskExecution.wait_payload_json,
                    TaskExecution.result_json,
                    TaskExecution.result_artifact_id,
                    TaskExecution.attempt,
                    TaskExecution.error_code,
                ).where(TaskExecution.id == task_id)
            )
        ).one()
    return {
        "status": row[0],
        "lease_owner": row[1],
        "lease_until": row[2],
        "not_before": row[3],
        "wait_kind": row[4],
        "wait_payload": row[5],
        "result": row[6],
        "result_artifact_id": row[7],
        "attempt": row[8],
        "error_code": row[9],
    }


def _success(payload: dict[str, Any]) -> dict[str, Any]:
    return {"status": "SUCCEEDED", "result": payload, "stderr": "", "exit_code": 0}


def test_interpret_maps_execution_into_explicit_outcomes() -> None:
    now = _now()
    completed = interpret_execution(_success({"answer": 42}), now=now)
    assert completed.kind is OutcomeKind.COMPLETED
    assert completed.result == {"answer": 42}

    resume_at = (now + timedelta(minutes=5)).isoformat()
    waiting = interpret_execution(
        _success(
            {"wait": {"external_ref": {"external_task_id": "ext-1"}, "not_before": resume_at}}
        ),
        now=now,
    )
    assert waiting.kind is OutcomeKind.WAITING
    assert waiting.wait_kind is WaitKind.EXTERNAL_POLL
    assert waiting.wait_payload == {"external_ref": {"external_task_id": "ext-1"}}
    assert waiting.not_before == now + timedelta(minutes=5)

    failed = interpret_execution({"status": "TIMED_OUT", "result": None, "stderr": "too slow"}, now=now)
    assert failed.kind is OutcomeKind.RETRYABLE_FAILURE

    cancelled = interpret_execution({"status": "CANCELLED", "result": None}, now=now)
    assert cancelled.kind is OutcomeKind.CANCELLED


async def test_waiting_releases_lease_and_is_claimable_after_not_before(
    tenant: TenantContext,
) -> None:
    """WAITING 持久化 external_ref/not_before 后释放 lease；到期后能被再次 claim。"""
    task = await persist_task(tenant)
    resume_at = _now() + timedelta(seconds=30)
    executor = _ScriptedExecutor(
        _success(
            {
                "wait": {
                    "external_ref": {"external_task_id": "ext-9"},
                    "not_before": resume_at.isoformat(),
                }
            }
        )
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    state = await _row(tenant, task.id)
    assert state["status"] == "WAITING_EXTERNAL"
    assert state["lease_owner"] is None, "等待不应继续占着 lease"
    assert state["lease_until"] is None
    assert state["wait_kind"] == "EXTERNAL_POLL"
    assert state["wait_payload"] == {"external_ref": {"external_task_id": "ext-9"}}
    assert state["not_before"] == resume_at

    # 未到期：另一实例 claim 不到
    other = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w2")
    assert await other._claimer.claim_one("w2") is None

    # 到期后可被再次 claim
    later = await other._claimer.claim_one("w2", now=resume_at + timedelta(seconds=1))
    assert later is not None and later.id == task.id


async def test_waiting_does_not_consume_retry_budget(tenant: TenantContext) -> None:
    """WAITING 是正常外部等待，不消耗 attempt。"""
    task = await persist_task(tenant)
    executor = _ScriptedExecutor(_success({"wait": {"external_ref": {}, "not_before": None}}))
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    state = await _row(tenant, task.id)
    assert state["status"] == "WAITING_EXTERNAL"
    assert state["wait_kind"] == "EXTERNAL_POLL"
    assert state["wait_payload"] == {"external_ref": {}}
    assert state["attempt"] == 1, "等待续接不消耗重试预算"
    assert state["not_before"] > _now(), "缺省 not_before 必须落在将来"



class _WaitThenFailExecutor:
    """前 N 次返回外部等待，之后抛出可重试失败，模拟轮询多轮后的偶发故障。"""

    def __init__(self, waits: int) -> None:
        self.waits = waits
        self.seen_refs: list[dict[str, Any]] = []
        self.trace_contexts: list[tuple[str, Any]] = []

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        payload = task.wait_payload_json if isinstance(task.wait_payload_json, dict) else {}
        self.seen_refs.append(dict(payload.get("external_ref") or {}))
        self.trace_contexts.append((current_trace_id(), get_log_context()["trace_id"]))
        if len(self.seen_refs) <= self.waits:
            ref = {"external_task_id": "ext-1", "poll": len(self.seen_refs)}
            return _success({"wait": {"external_ref": ref, "not_before": None}})
        raise TaskExecutionError("SKILL_EXECUTION_FAILED", "transient")


async def test_repeated_waits_keep_retry_budget_for_real_failures(tenant: TenantContext) -> None:
    """多轮外部轮询不消耗 attempt：等待 4 轮后的第一次失败仍应重试，而不是直接 FAILED。"""
    task = await persist_task(tenant, max_attempts=2, execution_snapshot_json=retry_safe_snapshot())
    executor = _WaitThenFailExecutor(waits=4)
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")
    moment = _now()
    for _ in range(5):
        moment += timedelta(minutes=5)
        assert await worker.run_once(now=moment) == task.id

    state = await _row(tenant, task.id)
    assert state["status"] == "QUEUED", "等待轮次不能把重试预算耗光"
    assert state["attempt"] == 1
    assert executor.seen_refs[1] == {"external_task_id": "ext-1", "poll": 1}, (
        "再次 claim 的执行必须看到上一轮 WAITING 落库的 external_ref"
    )
    assert task.trace_id and uuid.UUID(task.trace_id).version == 4
    assert task.trace_id != str(task.id)
    assert executor.trace_contexts == [(task.trace_id, task.trace_id)] * 5
    assert current_trace_id() == ""
    assert (await fetch_task(tenant, task.id)).trace_id == task.trace_id
    events = await fetch_events(tenant, task.id)
    assert events and {event.trace_id for event in events} == {task.trace_id}



async def test_deterministic_failure_is_not_retried(tenant: TenantContext) -> None:
    task = await persist_task(tenant, max_attempts=3)
    executor = _RaisingExecutor(TaskExecutionError("SKILL_SNAPSHOT_MISSING", "no frozen skill"))
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    state = await _row(tenant, task.id)
    assert state["status"] == "FAILED"
    assert state["attempt"] == 1


class _RaisingExecutor:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        raise self.error


async def test_denied_task_keeps_partial_result_before_failing(tenant: TenantContext) -> None:
    """审核拒绝先保存部分结果再失败：状态仍 FAILED，报告正文不随错误整单丢弃。"""
    task = await persist_task(tenant)
    partial = {
        "text": "已完成 30.30.12.2 的排查结论，后续命令被审核拒绝。",
        "denied": ["execute:COMMAND_BLOCKED"],
        "partial": True,
    }
    executor = _RaisingExecutor(
        TaskExecutionError(
            "COMMAND_BLOCKED", "adjudication denied tool call(s)", retryable=False, result=partial
        )
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    state = await _row(tenant, task.id)
    assert state["status"] == "FAILED"
    assert state["error_code"] == "COMMAND_BLOCKED"
    assert state["result"] == partial, "拒绝前的部分结果必须与失败终态一起落库"


async def test_retry_budget_is_exhausted_exactly_once(tenant: TenantContext) -> None:
    """重试到上限即 FAILED，不会多跑一次。"""
    task = await persist_task(tenant, max_attempts=2, execution_snapshot_json=retry_safe_snapshot())
    # TASK-008：缺少失败信封＝确定性失败；显式 retryable 才消耗重试预算。
    envelope = json.dumps(
        {"ok": False, "error": {"code": "UPSTREAM_5XX", "message": "boom", "retryable": True}}
    )
    executor = _ScriptedExecutor({"status": "FAILED", "result": None, "stderr": envelope})
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()
    first = await _row(tenant, task.id)
    assert first["status"] == "QUEUED", "首次失败应重试"
    assert first["result"] is None

    await worker.run_once(now=first["not_before"] + timedelta(seconds=1))

    final = await _row(tenant, task.id)
    assert final["status"] == "FAILED"
    assert final["attempt"] == 2, "attempt 不应超过 max_attempts"


async def test_completed_result_is_persisted_before_terminal(tenant: TenantContext) -> None:
    """结果与终态同事务落库：不存在 COMPLETED 但没有结果的窗口。"""
    task = await persist_task(tenant)
    executor = _ScriptedExecutor(_success({"answer": "ok"}))
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    state = await _row(tenant, task.id)
    assert state["status"] == "COMPLETED"
    assert state["result"] == {"answer": "ok"}
    assert state["lease_owner"] is None


async def test_terminal_task_is_not_overwritten_by_late_success(tenant: TenantContext) -> None:
    """已被别人置为终态的 Task，不会被迟到的成功结果覆盖。"""
    task = await persist_task(tenant)
    executor = _ScriptedExecutor(_success({"late": True}))
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")
    claimed = await worker._claimer.claim_one("w1")
    assert claimed is not None

    async with tenant.session_factory() as session:
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(status="FAILED", lease_owner=None, lease_until=None)
        )
        await session.commit()

    await worker._handle_outcome(
        claimed,
        TaskOutcome(kind=OutcomeKind.COMPLETED, result={"late": True}),
        now=_now(),
    )

    state = await _row(tenant, task.id)
    assert state["status"] == "FAILED", "迟到的成功覆盖了终态"
    assert state["result"] is None


async def test_large_result_uses_artifact_reference(tenant: TenantContext) -> None:
    """大结果沿已有 Artifact 引用契约：落 result_artifact_id，内联只保留预览。"""
    task = await persist_task(tenant)
    artifact_id = uuid.uuid4()
    executor = _ScriptedExecutor(
        _success({"result_artifact_id": str(artifact_id), "preview": "head...", "bytes": 5_000_000})
    )
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    state = await _row(tenant, task.id)
    assert state["result_artifact_id"] == artifact_id
    assert "result_artifact_id" not in (state["result"] or {}), "引用不应再内联回 result_json"


async def test_final_result_rejects_untrusted_artifact_code_without_counting_round_failure(
    tenant: TenantContext, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = await persist_task(tenant)
    payload = {"text": "private-body" + "x" * MAX_TOOL_RESULT_BYTES}
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    writes: list[str] = []

    def reject(request: httpx.Request) -> httpx.Response:
        writes.append(request.method)
        return httpx.Response(503, json={"code": "untrusted-marker"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
        worker = WorkerLoop(
            tenant.session_factory,
            tenant.settings,
            executor=_ScriptedExecutor(_success(payload)),
            instance_id="w1",
            artifacts=TaskArtifactClient("http://runtime", client),
        )
        assert await worker.run_once() == task.id

    state = await _row(tenant, task.id)
    assert writes == ["POST"]
    assert state["status"] == "COMPLETED" and state["result"] == payload
    warning, = [r for r in caplog.records if r.message == "task_result_externalization_failed"]
    assert warning.error_code == "TASK_ARTIFACT_UNAVAILABLE"
    assert warning.task_id == str(task.id) and warning.original_bytes > MAX_TOOL_RESULT_BYTES
    assert warning.exc_info is None
    observations = repr(vars(warning)) + metrics.render_metrics()
    assert "untrusted-marker" not in observations and "private-body" not in observations
    assert "context_compaction_total" not in metrics.render_metrics()


async def test_cancelled_execution_marks_task_cancelled(tenant: TenantContext) -> None:
    """技能返回 CANCELLED 时按取消落终态。"""
    task = await persist_task(tenant)
    executor = _ScriptedExecutor({"status": "CANCELLED", "result": None})
    worker = WorkerLoop(tenant.session_factory, tenant.settings, executor=executor, instance_id="w1")

    await worker.run_once()

    assert (await _row(tenant, task.id))["status"] == "CANCELLED"


async def test_keyboard_interrupt_stops_worker(tenant: TenantContext) -> None:
    """执行器抛未预期异常时走失败路径，不把循环带崩。"""
    class _Exploding:
        async def execute(self, task: TaskExecution) -> dict[str, Any]:
            raise RuntimeError("unexpected")

    task = await persist_task(tenant)
    worker = WorkerLoop(
        tenant.session_factory, tenant.settings, executor=_Exploding(), instance_id="w1"
    )

    await asyncio.wait_for(worker.run_once(), timeout=5)

    state = await _row(tenant, task.id)
    assert state["status"] in {"QUEUED", "FAILED"}


# ---------------------------------------------------- 评审回归（2026-10-06）


async def test_malformed_wait_result_fails_the_task_instead_of_parking_it(
    tenant: TenantContext,
) -> None:
    """Skill 结果违反协议 → 确定性 FAILED，而不是留在没有心跳的 RUNNING（评审 #14）。

    `interpret_execution` 此前在 `run_once` 的 try 之外，`dict(wait["external_ref"])` 之类
    的类型错会直接冒泡：既不记账也不失败，任务停在没有心跳的 RUNNING 等回收，然后重跑
    同一个确定性错误。
    """
    task = await persist_task(tenant)
    executor = _ScriptedExecutor(
        {"status": "SUCCEEDED", "result": {"wait": {"external_ref": 123}}}
    )
    worker = WorkerLoop(
        tenant.session_factory, tenant.settings, executor=executor, instance_id="worker-a"
    )

    assert await worker.run_once() == task.id

    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "FAILED", "协议违规必须收尾，不能留在 RUNNING"
    assert refreshed.error_code == "SKILL_RESULT_INVALID"
    assert refreshed.lease_owner is None


async def test_result_must_be_an_object() -> None:
    """`result` 不是对象即协议违规（评审 #14）——只认显式失败，不做宽容转换。"""
    with pytest.raises(TaskExecutionError) as excinfo:
        interpret_execution({"status": "SUCCEEDED", "result": ["not", "an", "object"]}, now=_now())

    assert excinfo.value.code == "SKILL_RESULT_INVALID"
