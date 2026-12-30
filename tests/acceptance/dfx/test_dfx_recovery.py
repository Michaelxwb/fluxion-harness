"""[E-04][E-05][B-03] 租约回收、deadline sweep 与 Schedule 边界（integration）。

真实边界：真实 PostgreSQL（迁移到 head）+ 真实 Redis + 真实 uvicorn 子进程（Console / Worker /
IM Gateway / 渠道探针）。崩溃与终态的判定**一律取自真实 PG 盘面**（租约行、状态、事件、
`finished_at`）与真实进程表，不用退出码或日志推断；等待一律以**绝对时刻**为界，不做无界 sleep。

- **E-04 `lease → Reaper → CAS`**：真实 `SIGKILL` 掉持有租约的 Worker 子进程，租约过期后由
  另一个真实 Worker reclaim（`RECLAIMED` 事件 + `attempt` 递增 + 新 `lease_owner`）；并显式构造
  「过期执行者晚到写入」的对照样本。用生产 `TaskClaimer` 领取后，分别验证执行前复核
  不启动失约任务、已经开始的执行晚到时终态 CAS **拒绝**覆盖盘面，
  同一路径在有效租约下写成功（正对照，证明断言非空）。Run 侧（`FAILED(RUN_ABANDONED)`
  与会话释放）由既有真实套件 `tests/acceptance/runtime/test_multipod_recovery.py` 承接
  （引用不复制，argv 见 TASK-005 契约表）。
- **E-05 `Scheduler sweep → PG`**：真实 Scheduler 节拍把超过 `deadline_at` 的 Task CAS 成
  `FAILED(TASK_DEADLINE_EXCEEDED)`；终态**仍按 `delivery_mode` 投递**——`FINAL_ONLY` 经真实
  IM Gateway `/internal/deliveries` 投到真实渠道探针并置 `SENT`（投递事实落库 + 探针收到），
  `NONE` 在同一窗口内不产生任何投递事实（同一投递循环在窗口内确实投递了 A 臂 → 负例非空）。
- **B-03 `Scheduler → Schedule`**：misfire 只 SKIP 不补发（无 Task、记原因码与跳过时刻、
  `scheduled_misfire_total` 经真实 `GET /metrics` 可见）；ONCE 成功后 `COMPLETED`、
  `completed_at` 非空、`next_fire_at` 为空。

**为什么不停断言「只有本用例的 Worker 动了手」**：claim 与 reap 在实现上是**全局**的
（`claimer.py::_claimable_conditions` 与 `worker/service.py::_requeue_expired` 都没有 tenant
谓词），环境里任何存活 Worker（别的套件、上一次被杀的运行留下的孤儿进程）都能领取/回收本租户的行。
因此本文件只断言与环境无关的不变式：行**被回收过**、接手者的 `lease_owner` **不等于**被杀者、
接手发生在租约过期**之后**、以及晚到的终态写入被 CAS 守卫拒绝。为使「谁领走」可控，
E-04/E-05 在基座 Worker 的**同一端口**上换入显式配置的 Worker（先停掉基座 Worker，收尾再起回来，
与 TASK-004 的 `_degraded_worker` 同口径）；即便如此，接手者是谁仍不断言。
"""

from __future__ import annotations

import re
import signal
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_agent_worker.worker.claimer import TaskClaimer
from muad_agent_worker.worker.service import WorkerLoop
from muad_common import SharedSettings
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.acceptance.task_schedule.environment import ServiceProcess, seed_v2_schedule

from .environment import (
    SCHEDULER_POLL_INTERVAL_SEC,
    TASK_DEADLINE_SWEEP_INTERVAL_SEC,
    TENANT,
    DfxStack,
    TaskSpec,
    await_no_extra_services,
    count_rows,
    count_task_events,
    instance_id,
    read_task_row,
    resolve_task_spec,
    run_async,
    run_db,
    stop_spawned_services,
    submit_task,
    swapped_workers,
)

pytestmark = pytest.mark.integration

POLL_INTERVAL_SEC = 0.2
# 负载下（整跑 `tests/acceptance` 时同机并发大量服务进程）服务启动与收敛都会变慢：
# 就绪、终态与进程收敛一律等到上限再失败，而不是启动后立刻断言。
READY_TIMEOUT_SEC = 60.0
RUNNING_TIMEOUT_SEC = 60.0
TERMINAL_TIMEOUT_SEC = 120.0

# E-04：被 SIGKILL 的 Worker 用**显式短租约**（基座默认 30s，见 `environment.TASK_LEASE_SEC`），
# 使「租约过期 → 被接手」成为可在用例内等待的事件；心跳仍是 1s（远小于租约）。
RECOVERY_LEASE_SEC = 6
RECOVERY_HEARTBEAT_SEC = 1
# 被杀 Worker 正在执行的时长：必须显著长于「观察到 RUNNING → SIGKILL」的窗口，否则它会自己跑完。
VICTIM_SLEEP_SEC = 12

# 「过期执行者晚到写入」对照样本：stale 行用 2s 租约（很快过期），fresh 行用长租约（正对照必须写成功）。
STALE_OWNER = "dfx-stale-executor"
STALE_LEASE_SEC = 3
FRESH_OWNER = "dfx-fresh-executor"
FRESH_LEASE_SEC = 300
# 占住唯一存活 Worker 的时长：必须覆盖「领两行 → 等租约过期 → 晚到写入」这段窗口。
BLOCKER_SLEEP_SEC = 20

# E-05：deadline sweep 的真实节拍（生产默认 30s 间隔 + 10s 轮询粒度）。
# 镜像**验收栈注入的值**，不写死生产默认（30 / 10）：写死会让注入失效，或更糟 ——
# 注入生效了但断言窗口仍按旧默认算，两边脱节。取值见 .environment 的对应常量。
DEADLINE_SWEEP_SEC = TASK_DEADLINE_SWEEP_INTERVAL_SEC
SCHEDULER_POLL_SEC = SCHEDULER_POLL_INTERVAL_SEC
# 「30s 内」的可观测上界：sweep 间隔 30s，但 sweep 只在 Scheduler 轮询拍点上执行，
# 因此从 deadline 到终态的真实上界是「一个 sweep 间隔 + 一个轮询拍点」。
DEADLINE_BUDGET_SEC = float(DEADLINE_SWEEP_SEC + SCHEDULER_POLL_SEC)
DELIVERY_TIMEOUT_SEC = 90.0
# 负例的安静窗口：≥ 2 个投递轮询拍点（生产默认 5s），窗口内 A 臂确实投递成功（非空对照）。
DELIVERY_QUIET_SEC = 12.0
# 本用例自造的投递路由：真实 IM Gateway → 真实渠道探针，不经第三方实网。
DELIVERY_ROUTE: dict[str, Any] = {
    "channel": "WECOM",
    "bot_id": "dfx-recovery-bot",
    "external_user_id": "dfx-recovery-user",
    "external_conversation_id": "dfx-recovery-conversation",
}
SCHEDULE_ROUTE: dict[str, Any] = {
    "channel": "WECOM",
    "bot_id": "dfx-recovery-schedule-bot",
    "external_user_id": "dfx-recovery-user",
    "external_conversation_id": "dfx-recovery-conversation",
}
SKIP_MISFIRE = "SCHEDULE_MISFIRE_SKIPPED"
TASK_DEADLINE_EXCEEDED = "TASK_DEADLINE_EXCEEDED"
MISFIRE_METRIC = "scheduled_misfire_total"


@pytest.fixture(scope="module", autouse=True)
def _stop_spawned(live_stack: DfxStack) -> Iterator[None]:
    """模块收尾：停掉用例内换入/还原的服务进程（依赖 `live_stack` 以保证先于其清理执行）。

    基座的 `stop_dfx_stack` 只停它自己创建的那批对象；用例内还原到同一端口的 Worker 是**另一个**
    进程对象，不在这里收掉就会成为孤儿，继续连同一个测试库。
    """
    yield
    stop_spawned_services()


def _database_url() -> str:
    return SharedSettings().require_database_url()


def _new_key(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _submit(
    stack: DfxStack,
    http: httpx.Client,
    spec: TaskSpec,
    *,
    delivery_mode: str = "NONE",
    delivery_route: dict[str, Any] | None = None,
    **input_data: Any,
) -> uuid.UUID:
    """经真实 HTTP 提交一个 Task，返回 PG 里的真实 task id。"""
    submitted = submit_task(
        stack,
        http,
        spec,
        input_data=input_data,
        idempotency_key=_new_key("dfx-recovery"),
        delivery_mode=delivery_mode,
        delivery_route=delivery_route,
    )
    return uuid.UUID(str(submitted["task_id"]))


def _await_row(
    task_id: uuid.UUID, predicate: Callable[[dict[str, Any]], bool], *, what: str, timeout_sec: float
) -> dict[str, Any]:
    """有界轮询真实 PG：以绝对时刻为界，条件不成立就带着最后盘面失败。"""
    deadline = time.monotonic() + timeout_sec
    row: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        row = read_task_row(task_id)
        assert row is not None, f"PG 中不存在 task {task_id}"
        if predicate(row):
            return row
        time.sleep(POLL_INTERVAL_SEC)
    raise AssertionError(f"task {task_id} 未在 {timeout_sec}s 内{what}，最后盘面：{row}")


def _await_status(task_id: uuid.UUID, status: str, *, timeout_sec: float) -> dict[str, Any]:
    return _await_row(
        task_id, lambda row: row["status"] == status, what=f"到达 {status}", timeout_sec=timeout_sec
    )


def _await_lease_expired(task_id: uuid.UUID, *, timeout_sec: float) -> dict[str, Any]:
    """严格版：等到行上的租约**真的过期**（`lease_until < now`）。

    只用于**不会有接手者**的样本（如「过期执行者晚到写入」的 stale 行——唯一存活 Worker 被 blocker
    占住）：那里过期态是稳定可观测的。E-04 主链不能用它（接手可能抢在轮询之前完成，见下）。
    """
    return _await_row(
        task_id,
        lambda row: row["lease_until"] is not None and row["lease_until"] < datetime.now(UTC),
        what="租约过期",
        timeout_sec=timeout_sec,
    )


def _await_lease_expired_or_reclaimed(task_id: uuid.UUID, *, timeout_sec: float) -> dict[str, Any]:
    """等到「租约过期」这一步确实发生过——**接受两种合法落点**，不赌能抓到那个瞬态中间态。

    ① 盘面上抓到过期租约（`lease_until < now`）：本用例想观测的中间态；
    ② **已经被接手**（`attempt` 递增，或行已终态并释放租约）：过期 → 接手已经发生，此时接手者的
       租约是未来时刻或已释放，那个瞬态**不可能再被等回来**。

    实测（CI run #75，2026-10-01）：接手先于轮询落地 ⇒ 旧写法把瞬态等成 36s 超时并判失败，而盘面
    完全正确（`COMPLETED` + `attempt=2` + `result_json.probe=killed`）。「接手发生在过期之后」不靠本函数，
    由 `_assert_sigkill_reclaim` 用**事件时间戳**断言（绝对时刻，心跳随进程停止）。
    """
    return _await_row(
        task_id,
        lambda row: (row["lease_until"] is not None and row["lease_until"] < datetime.now(UTC))
        or row["attempt"] > 1
        or row["status"] in {"COMPLETED", "FAILED", "CANCELLED"},
        what="租约过期（或被接手）",
        timeout_sec=timeout_sec,
    )


def _read_events(task_id: uuid.UUID) -> list[dict[str, Any]]:
    """逐行回读真实事件流（`seq` 升序）：租约与终态的事实以事件流为准。"""

    async def query(factory: Any) -> list[dict[str, Any]]:
        async with factory() as session:
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT seq, event_type, payload_json, create_time FROM task.task_event"
                        " WHERE tenant_id = :t AND entity_type = 'EXECUTION' AND entity_id = :id ORDER BY seq"
                    ),
                    {"t": TENANT, "id": task_id},
                )
            ).all()
        return [
            {
                "seq": row[0],
                "event_type": row[1],
                "payload": row[2],
                "create_time": row[3],
            }
            for row in rows
        ]

    return cast(list[dict[str, Any]], run_db(query))


def _claim_events(task_id: uuid.UUID) -> list[dict[str, Any]]:
    """`CLAIMED` 事件的真实载荷（含 `lease_owner`/`attempt`）：接手者是谁看这里。"""
    return [event for event in _read_events(task_id) if event["event_type"] == "CLAIMED"]


def _claimable_task_ids() -> list[uuid.UUID]:
    """全局可领行（claim 无 tenant 谓词）：对照样本要求此刻没有本用例之外的可领残留。"""

    async def query(factory: Any) -> list[uuid.UUID]:
        async with factory() as session:
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT id FROM task.task_execution WHERE status IN ('QUEUED','WAITING')"
                        " AND not_before <= now() AND cancel_requested IS FALSE"
                        " AND is_deleted IS FALSE"
                    )
                )
            ).all()
        return [row[0] for row in rows]

    return cast(list[uuid.UUID], run_db(query))


def _sigkill(process: ServiceProcess) -> None:
    """真实 `SIGKILL`（不是 terminate、不是异常退出）：崩溃注入点。"""
    handle = process._process
    assert handle is not None, f"{process.name} 未启动"
    handle.send_signal(signal.SIGKILL)
    handle.wait(timeout=10)
    assert handle.poll() is not None, f"{process.name} 未被杀死"


class _FixedClaimer:
    """把「已由生产 `TaskClaimer` 领到的行」交给 `run_once`：不重复实现 claim 语义。"""

    def __init__(self, task: TaskExecution) -> None:
        self._task = task

    async def claim_one(self, instance_id: str, *, now: datetime | None = None) -> TaskExecution:
        return self._task


class _ResultExecutor:
    """执行器替身（本层允许：纯函数替身）：把给定结果原样交回 `interpret_execution`。"""

    def __init__(self, result: dict[str, Any]) -> None:
        self._result = result
        self.calls = 0

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        self.calls += 1
        return {"status": "SUCCEEDED", "result": self._result, "stderr": "", "exit_code": 0}


def _claim_in_process(task_id: uuid.UUID, instance_id: str, *, lease_sec: int) -> TaskExecution:
    """用生产 `TaskClaimer` 单次领取指定行；领到别的行即失败（共享库里有本用例之外的可领残留）。"""

    async def claim() -> TaskExecution:
        engine = create_async_engine(_database_url())
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            settings = SharedSettings(task_lease_sec=lease_sec, task_heartbeat_sec=RECOVERY_HEARTBEAT_SEC)
            claimer = TaskClaimer(factory, settings)
            task = await claimer.claim_one(instance_id)
        finally:
            await engine.dispose()
        assert task is not None, f"没有可领的行（{task_id} 应仍在队列里）"
        assert task.id == task_id, f"claim 领到了别的行（{task.id}）：共享库有其它可领残留"
        return task

    return run_async(claim)


def _run_terminal_write(
    task: TaskExecution, *, instance_id: str, result: dict[str, Any], lease_sec: int, stale: bool = False
) -> uuid.UUID | None:
    """过期领取不得启动执行器。另向生产收尾路径注入已经在途的执行结果，验证第二道守卫。"""

    async def run() -> uuid.UUID | None:
        engine = create_async_engine(_database_url())
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            executor = _ResultExecutor(result)
            loop = WorkerLoop(
                factory,
                SharedSettings(task_lease_sec=lease_sec, task_heartbeat_sec=RECOVERY_HEARTBEAT_SEC),
                executor=executor,
                claimer=cast(TaskClaimer, _FixedClaimer(task)),
                instance_id=instance_id,
            )
            try:
                outcome = await loop.run_once()
                if stale:
                    assert executor.calls == 0, "失效的领取不应再次执行"
                    await loop._handle_success(task, result, now=None)
                else:
                    assert executor.calls == 1, "有效的领取必须执行一次"
            finally:
                await loop.aclose()
        finally:
            await engine.dispose()
        return outcome

    return run_async(run)


def _assert_sigkill_reclaim(
    task_id: uuid.UUID, *, victim_owner: str, last_heartbeat_at: datetime
) -> dict[str, Any]:
    """E-04 主链的不变式：被回收过、接手者不是被杀者、接手发生在租约过期之后。

    断言的是**与环境无关的不变式**而不是「恰好一次」：claim 与 reap 都是全局的，负载下接手者
    可能被别的存活 Worker 抢先（甚至多接手一次），所以只要求「被杀者的首次 claim → 租约过期后
    至少一次由**别人**完成的接手」，不要求接手恰好一次、也不要求接手者是本用例的哪个进程。
    """
    row = _await_status(task_id, "COMPLETED", timeout_sec=TERMINAL_TIMEOUT_SEC)
    claims = _claim_events(task_id)
    assert len(claims) >= 2, f"claim 次数不足（期望被杀者 + 至少一个接手者）：{claims}"
    assert claims[0]["payload"]["lease_owner"] == victim_owner, (
        f"首次 claim 的租约归属不是被杀者：{claims[0]['payload']}"
    )
    handovers = claims[1:]
    assert all(event["payload"]["lease_owner"] != victim_owner for event in handovers), (
        "被杀者死后又重新领到了这一行（进程未真的停止）"
    )
    # 绝对时刻：首次接手必须发生在被杀者的租约过期之后（心跳已随进程停止，租约不会再被续）。
    expired_after = last_heartbeat_at + timedelta(seconds=RECOVERY_LEASE_SEC)
    assert handovers[0]["create_time"] > expired_after, (
        f"接手发生在租约过期之前（{handovers[0]['create_time']} <= {expired_after}）"
    )
    assert row["attempt"] >= 2, f"接手必须保留并递增 attempt：{row['attempt']}"
    assert row["result_json"] is not None and row["result_json"].get("probe") == "killed"
    assert row["lease_owner"] is None and row["lease_until"] is None, "终态必须释放租约"
    assert row["finished_at"] is not None
    assert count_task_events(task_id, "RECLAIMED") >= 1, "租约过期必须留下 RECLAIMED 事件"
    return row


def _sigkill_reclaim_arm(
    live_stack: DfxStack,
    http: httpx.Client,
    tmp_path: Path,
    start: Callable[..., ServiceProcess],
    spec: TaskSpec,
) -> tuple[uuid.UUID, ServiceProcess]:
    """E-04 主链：真实 SIGKILL 一个持有租约的 Worker → 租约过期 → 另一个真实 Worker 接手。"""
    victim = start(
        "worker-victim",
        TASK_LEASE_SEC=str(RECOVERY_LEASE_SEC),
        TASK_HEARTBEAT_SEC=str(RECOVERY_HEARTBEAT_SEC),
    )
    victim_owner = instance_id(victim)
    task_id = _submit(live_stack, http, spec, sleep_sec=VICTIM_SLEEP_SEC, probe="killed")
    _grant_crash_retry_budget(task_id)  # 被杀之后要由接手者跑完，不能一次崩溃就用光预算
    # 前置：这一行必须真的被**被杀进程**领走（判据是 PG 的 lease_owner，不是进程状态）。
    held = _await_row(
        task_id,
        lambda row: row["status"] == "RUNNING" and row["lease_owner"] == victim_owner,
        what=f"被 {victim_owner} 领取并执行",
        timeout_sec=RUNNING_TIMEOUT_SEC,
    )
    last_heartbeat_at = cast(datetime, held["heartbeat_at"])
    assert held["lease_until"] is not None and held["attempt"] == 1

    _sigkill(victim)  # 真实进程终止
    # 租约还没过期：此刻谁都不能合法接手（接手只能来自 reclaim 之后的重新 claim）。
    before_expiry = cast(dict[str, Any], read_task_row(task_id))
    assert before_expiry["lease_owner"] == victim_owner, "被杀后租约不应立即易主"
    # 接手者用基座默认租约（30s/心跳 1s，30x 余量）：它要长期持有这一行，租约太短会被负载惊扰。
    survivor = start("worker-survivor")
    _await_lease_expired_or_reclaimed(task_id, timeout_sec=RECOVERY_LEASE_SEC + 30.0)
    _assert_sigkill_reclaim(task_id, victim_owner=victim_owner, last_heartbeat_at=last_heartbeat_at)
    return task_id, survivor


def _grant_crash_retry_budget(task_id: uuid.UUID, *, attempts: int = 3) -> None:
    """给这一行留出崩溃重试预算，并声明它是可重试的。

    回收**要过重试预算**（2026-10-06 评审 #13：崩溃回收此前会无限重启），而验收栈按租户
    种的是 `task.max_attempts = 1`（E-01/E-02 用它表达「一次失败即终态」）。本用例观测的是
    「崩溃后由**别人**接手并跑完」，所以只给这两行放预算，不动栈级设置。
    同时把冻结的 retry_safety 标成 IDEMPOTENT：产品对未声明的快照按 NON_RETRYABLE 处理，
    崩溃后落 `TASK_RESULT_UNVERIFIED` 而不是重排；本用例要验证的正是重排/接手链路。
    """

    async def update(factory: Any) -> None:
        async with factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE task.task_execution SET max_attempts = :attempts,"
                    " execution_snapshot_json = jsonb_set("
                    "  COALESCE(execution_snapshot_json, '{}'::jsonb),"
                    "  '{budget,retry_safety}', '\"IDEMPOTENT\"'::jsonb, true)"
                    " WHERE tenant_id = :t AND id = :id"
                ),
                {"attempts": attempts, "t": TENANT, "id": task_id},
            )
            await session.commit()

    run_db(update)


def _assert_lease_write_guards(fresh_task: TaskExecution, stale_task: TaskExecution) -> None:
    fresh_id, stale_id = fresh_task.id, stale_task.id
    # 正对照：同一条终态写路径在有效租约下**确实会写**（否则下面的拒绝可能是空断言）。
    assert (
        _run_terminal_write(
            fresh_task, instance_id=FRESH_OWNER, result={"probe": "fresh"}, lease_sec=FRESH_LEASE_SEC
        )
        == fresh_id
    )
    fresh_row = _await_status(fresh_id, "COMPLETED", timeout_sec=TERMINAL_TIMEOUT_SEC)
    assert fresh_row["result_json"] == {"probe": "fresh"}
    assert fresh_row["attempt"] == 1 and fresh_row["lease_owner"] is None

    # 负例一：租约过期但行仍 RUNNING 仍归属过期执行者 —— 唯一失效的条件就是租约到期。
    stale_row = _await_lease_expired(stale_id, timeout_sec=STALE_LEASE_SEC + 30.0)
    assert stale_row["status"] == "RUNNING" and stale_row["lease_owner"] == STALE_OWNER, (
        f"样本前置换状态不成立（唯一失效的条件应是租约到期）：{stale_row}"
    )
    assert (
        _run_terminal_write(
            stale_task, instance_id=STALE_OWNER, result={"probe": "stale"}, lease_sec=STALE_LEASE_SEC,
            stale=True,
        )
        == stale_id
    )
    after = cast(dict[str, Any], read_task_row(stale_id))
    assert after == stale_row, f"租约守卫失效：过期执行者覆盖了盘面 {stale_row} → {after}"
    assert count_task_events(stale_id, "COMPLETED") == 0
    assert count_task_events(stale_id, "CANCELLED") == 0


def _stale_write_control_sample(
    live_stack: DfxStack,
    http: httpx.Client,
    spec: TaskSpec,
    start: Callable[..., ServiceProcess],
) -> None:
    """「过期执行者晚到写入」对照样本：同一终态写路径 × 有效租约（正例）/ 过期租约（负例）。"""
    # 维护循环独立于执行槽：正常 30s 拍点可能在租约刚过期时就把行重排（QUEUED 无 lease），
    # 让「过期但仍 RUNNING 归旧主」的瞬态不可观测。先起一个长回收间隔的 Worker 占住槽并
    # 保持过期态稳定，完成晚到写入断言后再换回正常 Worker 回收/接手。
    blocker_worker = start("worker-blocker", RUN_REAPER_INTERVAL_SEC="3600")
    # 让唯一存活的 Worker 忙于一条长任务，使样本的 claim 在窗口内可控（claim 本身仍走生产实现）。
    blocker_id = _submit(live_stack, http, spec, sleep_sec=BLOCKER_SLEEP_SEC, probe="blocker")
    _await_row(
        blocker_id,
        lambda row: row["status"] == "RUNNING",
        what="被存活 Worker 领取（占住单循环）",
        timeout_sec=RUNNING_TIMEOUT_SEC,
    )
    stale_id = _submit(live_stack, http, spec, sleep_sec=0, probe="stale")
    _grant_crash_retry_budget(stale_id)  # 下面要让存活 Worker 回收并接手这一行
    fresh_id = _submit(live_stack, http, spec, sleep_sec=0, probe="fresh")
    claimable = _claimable_task_ids()
    assert set(claimable) == {stale_id, fresh_id}, (
        f"对照样本要求此刻只有本用例的两行可领（claim 是全局的）：{claimable}"
    )
    stale_task = _claim_in_process(stale_id, STALE_OWNER, lease_sec=STALE_LEASE_SEC)
    fresh_task = _claim_in_process(fresh_id, FRESH_OWNER, lease_sec=FRESH_LEASE_SEC)

    _assert_lease_write_guards(fresh_task, stale_task)

    # 存活 Worker 空出手来后按 lease 过期 reclaim 这一行并重新领取（产生新终态）。
    _await_status(blocker_id, "COMPLETED", timeout_sec=TERMINAL_TIMEOUT_SEC)
    blocker_worker.stop()
    start("worker-reclaimer")
    revived = _await_status(stale_id, "COMPLETED", timeout_sec=TERMINAL_TIMEOUT_SEC)
    assert revived["attempt"] == 2 and revived["result_json"]["probe"] == "stale"
    assert count_task_events(stale_id, "RECLAIMED") == 1

    # 负例二（终态守卫）：过期执行者的晚到写入不得覆盖接手者写下的新终态。
    assert (
        _run_terminal_write(
            stale_task,
            instance_id=STALE_OWNER,
            result={"probe": "stale-overwrite"},
            lease_sec=STALE_LEASE_SEC,
            stale=True,
        )
        == stale_id
    )
    final = cast(dict[str, Any], read_task_row(stale_id))
    assert final == revived, f"新终态被过期执行者覆盖：{revived} → {final}"
    assert final["result_json"]["probe"] == "stale", "接手者的终态结果被替换"


def test_e04_sigkill_worker_is_reclaimed_and_stale_write_is_refused(
    live_stack: DfxStack, http: httpx.Client, tmp_path: Path
) -> None:
    """[E-04] 真实 SIGKILL → 租约过期 → 另一 Worker reclaim；过期执行者的晚到写入被 CAS 拒绝。"""
    spec = resolve_task_spec(live_stack, http)
    with swapped_workers(live_stack, tmp_path) as start:
        killed_id, survivor = _sigkill_reclaim_arm(live_stack, http, tmp_path, start, spec)
        survivor.stop()
        _stale_write_control_sample(live_stack, http, spec, start)
    await_no_extra_services()
    assert count_rows("task.task_execution", live_stack.tenant_id, "id = :id", {"id": killed_id}) == 1


def _expire_deadline(task_ids: list[uuid.UUID], *, seconds: int = 2) -> dict[uuid.UUID, datetime]:
    """把真实 `deadline_at` 列推到即将到期（真实列写入）：返回逐行回读的截止时刻。"""

    async def update(factory: Any) -> dict[uuid.UUID, datetime]:
        deadlines: dict[uuid.UUID, datetime] = {}
        async with factory() as session:
            for task_id in task_ids:
                row = (
                    await session.execute(
                        sa.text(
                            "UPDATE task.task_execution SET deadline_at = now()"
                            " + make_interval(secs => :secs)"
                            " WHERE tenant_id = :t AND id = :id RETURNING deadline_at"
                        ),
                        {"t": TENANT, "id": task_id, "secs": seconds},
                    )
                ).one()
                deadlines[task_id] = row[0]
            await session.commit()
        return deadlines

    deadlines = cast(dict[uuid.UUID, datetime], run_db(update))
    assert set(deadlines) == set(task_ids), f"deadline_at 未作用到全部样本：{deadlines}"
    return deadlines


def _assert_deadline_swept(
    task_id: uuid.UUID, deadline_at: datetime, *, label: str
) -> dict[str, Any]:
    """E-05 主链：deadline 到期后由 Scheduler sweep CAS 失败终态，且量级符合 30s 承诺。"""
    row = _await_row(
        task_id,
        lambda item: item["status"] == "FAILED",
        what="被 sweep CAS 成失败终态",
        timeout_sec=DEADLINE_BUDGET_SEC + 30.0,
    )
    assert row["error_code"] == TASK_DEADLINE_EXCEEDED, f"{label} 错误码不符：{row}"
    assert row["finished_at"] is not None and row["lease_owner"] is None
    assert row["lease_until"] is None, "终态必须释放租约"
    assert count_task_events(task_id, "DEADLINE_EXCEEDED") == 1
    elapsed = cast(datetime, row["finished_at"]) - deadline_at
    assert elapsed >= timedelta(0), f"{label} 在 deadline 之前就被判失败：{elapsed}"
    assert elapsed <= timedelta(seconds=DEADLINE_BUDGET_SEC), (
        f"{label} 超过 {DEADLINE_BUDGET_SEC}s 才被 sweep（实测 {elapsed}）"
    )
    return row


def _outbox_rows(task_id: uuid.UUID) -> list[dict[str, Any]]:
    """该 Task 的外部交接事实：只读真实 PG。"""

    async def query(factory: Any) -> list[dict[str, Any]]:
        async with factory() as session:
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT status, target_key, message_key FROM task.message_outbox"
                        " WHERE tenant_id = :t AND task_id = :id AND NOT is_deleted"
                        " ORDER BY target_key"
                    ),
                    {"t": TENANT, "id": task_id},
                )
            ).all()
        return [
            {"status": row[0], "target_key": row[1], "message_key": row[2]}
            for row in rows
        ]

    return cast(list[dict[str, Any]], run_db(query))


def _assert_delivery_by_mode(
    deliverable_id: uuid.UUID,
    silent_id: uuid.UUID,
    *,
    timeout_sec: float = DELIVERY_TIMEOUT_SEC,
) -> None:
    """FINAL_ONLY 登记一条原目标交接；NONE 不产生投递事实。"""
    deadline = time.monotonic() + timeout_sec
    rows: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        rows = _outbox_rows(deliverable_id)
        if rows:
            break
        time.sleep(POLL_INTERVAL_SEC)
    assert len(rows) == 1, f"FINAL_ONLY 应只登记一条外部交接：{rows}"
    assert rows[0]["message_key"] == f"execution:{deliverable_id}:final"
    assert rows[0]["status"] in {
        "PREPARING",
        "PENDING",
        "APPLIED",
        "DELIVERED",
        "UNKNOWN",
        "FAILED",
    }
    assert _outbox_rows(silent_id) == [], "NONE 不得产生投递事实"


def test_e05_deadline_sweep_cas_and_delivery_by_mode(
    live_stack: DfxStack, http: httpx.Client, tmp_path: Path
) -> None:
    """[E-05] 超时 Task 被 CAS 失败，并按 delivery_mode 登记/不登记外部交接。"""
    del tmp_path
    spec = resolve_task_spec(live_stack, http)
    deliverable_id = _submit(
        live_stack,
        http,
        spec,
        sleep_sec=60,
        probe="deadline-delivery",
        delivery_mode="FINAL_ONLY",
        delivery_route=DELIVERY_ROUTE,
    )
    silent_id = _submit(live_stack, http, spec, sleep_sec=60, probe="deadline-silent")
    deadlines = _expire_deadline([deliverable_id, silent_id])
    _assert_deadline_swept(deliverable_id, deadlines[deliverable_id], label="FINAL_ONLY 样本")
    _assert_deadline_swept(silent_id, deadlines[silent_id], label="NONE 样本")
    _assert_delivery_by_mode(deliverable_id, silent_id)
    await_no_extra_services()

def _create_schedule(
    http: httpx.Client,
    stack: DfxStack,
    *,
    name: str,
    schedule: dict[str, Any],
    route: dict[str, Any],
) -> dict[str, Any]:
    """直插 v2 Schedule/Revision/Route（创建入口已是 Draft + 确认）。"""
    del http, route
    if schedule["type"] == "ONCE":
        schedule_id = seed_v2_schedule(
            stack,
            cron=None,
            recurrence_kind="ONCE",
            run_at=datetime.fromisoformat(schedule["run_at"]),
            name=name,
        )
    else:
        schedule_id = seed_v2_schedule(stack, cron=schedule["cron"], name=name)
    return {"schedule_id": schedule_id}


def _read_schedule(schedule_id: uuid.UUID) -> dict[str, Any] | None:
    """从真实 PG 逐行回读 Schedule 盘面。"""

    async def query(factory: Any) -> dict[str, Any] | None:
        async with factory() as session:
            row = (
                await session.execute(
                    sa.text(
                        "SELECT status, next_fire_at, last_fire_at, ended_at, end_reason,"
                        " occurrence_count, config_version FROM task.task_schedule"
                        " WHERE tenant_id = :t AND id = :id"
                    ),
                    {"t": TENANT, "id": schedule_id},
                )
            ).one_or_none()
        if row is None:
            return None
        keys = (
            "status",
            "next_fire_at",
            "last_fire_at",
            "ended_at",
            "end_reason",
            "occurrence_count",
            "config_version",
        )
        return dict(zip(keys, row, strict=True))

    return cast("dict[str, Any] | None", run_db(query))


def _await_schedule(
    schedule_id: uuid.UUID, predicate: Callable[[dict[str, Any]], bool], *, what: str
) -> dict[str, Any]:
    """有界轮询真实 PG 的 Schedule 行（Scheduler 轮询拍点默认 10s）。"""
    deadline = time.monotonic() + 3 * SCHEDULER_POLL_SEC + 30.0
    row = _read_schedule(schedule_id)
    while time.monotonic() < deadline:
        assert row is not None, f"PG 中不存在 schedule {schedule_id}"
        if predicate(row):
            return row
        time.sleep(POLL_INTERVAL_SEC)
        row = _read_schedule(schedule_id)
    raise AssertionError(f"schedule {schedule_id} 未在窗口内{what}，最后盘面：{row}")


def _miss_fire(schedule_id: uuid.UUID, *, ago: timedelta) -> None:
    """把 `next_fire_at` 推回到过去（真实列写入）：制造「错过触发」。"""

    async def update(factory: Any) -> None:
        async with factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE task.task_schedule SET next_fire_at = now() - make_interval(secs => :secs)"
                    " WHERE tenant_id = :t AND id = :id"
                ),
                {"t": TENANT, "id": schedule_id, "secs": ago.total_seconds()},
            )
            await session.commit()

    run_db(update)


def _latest_fire(schedule_id: uuid.UUID) -> dict[str, Any] | None:
    async def query(factory: Any) -> dict[str, Any] | None:
        async with factory() as session:
            row = (
                await session.execute(
                    sa.text(
                        "SELECT status, skip_reason, missed_count, scheduled_at FROM task.schedule_fire"
                        " WHERE tenant_id = :t AND schedule_id = :id"
                        " ORDER BY create_time DESC LIMIT 1"
                    ),
                    {"t": TENANT, "id": schedule_id},
                )
            ).one_or_none()
        if row is None:
            return None
        return {
            "status": row[0],
            "skip_reason": row[1],
            "missed_count": row[2],
            "scheduled_at": row[3],
        }

    return cast("dict[str, Any] | None", run_db(query))


def _schedule_tasks(schedule_id: uuid.UUID) -> list[dict[str, Any]]:
    """该 Schedule 真实创建出来的 Task（补发与否的判据）。"""

    async def query(factory: Any) -> list[dict[str, Any]]:
        async with factory() as session:
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT id, status, task_type, trigger_type, attempt FROM task.task_execution"
                        " WHERE tenant_id = :t AND schedule_id = :id ORDER BY create_time"
                    ),
                    {"t": TENANT, "id": schedule_id},
                )
            ).all()
        return [
            {"id": row[0], "status": row[1], "task_type": row[2], "trigger_type": row[3]}
            for row in rows
        ]

    return cast(list[dict[str, Any]], run_db(query))


def _metric_value(worker_url: str, name: str) -> float:
    """真实 `GET /metrics`（Prometheus 文本）里的指标总和：计数可见性取自真实进程出口。"""
    response = httpx.get(f"{worker_url}/metrics", timeout=5.0)
    assert response.status_code == 200, response.text
    pattern = re.compile(rf"^{re.escape(name)}(?:\{{[^}}]*\}})?\s+([0-9eE+.\-]+)$")
    total = 0.0
    for line in response.text.splitlines():
        match = pattern.match(line.strip())
        if match:
            total += float(match.group(1))
    return total


def test_b03_schedule_misfire_skip_and_once_terminal(
    live_stack: DfxStack, http: httpx.Client
) -> None:
    """[B-03] misfire 只 SKIP 不补发并计数；ONCE 成功后 COMPLETED、completed_at 非空、next_fire_at 为空。"""
    misfire_before = _metric_value(live_stack.worker_url, MISFIRE_METRIC)

    cron = _create_schedule(
        http,
        live_stack,
        name=f"dfx-recovery-cron-{uuid.uuid4().hex[:8]}",
        # 闰日 cron：下一次计划槽远在未来，避免最近槽落在 misfire_grace_sec 内被当成正常触发。
        schedule={"type": "CRON", "cron": "0 0 29 2 *", "timezone": "UTC"},
        route=SCHEDULE_ROUTE,
    )
    cron_id = uuid.UUID(str(cron["schedule_id"]))
    _miss_fire(cron_id, ago=timedelta(days=1))
    skipped = _await_schedule(
        cron_id, lambda row: row["occurrence_count"] > 0, what="记下错过触发"
    )
    assert skipped["status"] == "ACTIVE", "CRON 跳过不是终态"
    assert skipped["next_fire_at"] is not None and skipped["next_fire_at"] > datetime.now(UTC)
    assert skipped["last_fire_at"] is None
    fire = _latest_fire(cron_id)
    assert fire is not None and fire["status"] == "SKIPPED" and fire["skip_reason"] == "MISFIRE", fire
    assert _schedule_tasks(cron_id) == [], "错过触发不得补发 Task"
    assert _metric_value(live_stack.worker_url, MISFIRE_METRIC) == misfire_before + 1, (
        "跳过必须累加 scheduled_misfire_total"
    )

    run_at = datetime.now(UTC) - timedelta(seconds=2)
    once = _create_schedule(
        http,
        live_stack,
        name=f"dfx-recovery-once-{uuid.uuid4().hex[:8]}",
        schedule={"type": "ONCE", "run_at": run_at.isoformat(), "timezone": "UTC"},
        route=SCHEDULE_ROUTE,
    )
    once_id = uuid.UUID(str(once["schedule_id"]))
    fired = _await_schedule(once_id, lambda row: row["status"] == "ENDED", what="触发完成")
    assert fired["ended_at"] is not None, "ONCE 成功必须有 ended_at"
    assert fired["next_fire_at"] is None, "ONCE 成功后 next_fire_at 必须为空"
    assert fired["end_reason"] == "COMPLETED", fired
    assert fired["last_fire_at"] is not None

    tasks = _schedule_tasks(once_id)
    assert len(tasks) == 1, f"ONCE 必须恰好创建一个 Task：{tasks}"
    assert tasks[0]["trigger_type"] == "SCHEDULED" and tasks[0]["task_type"] == "SKILL"

    # 恰好一次：再等一个 Scheduler 拍点，不得补出第二个 Task（终态 Schedule 不再被 claim）。
    quiet_deadline = time.monotonic() + SCHEDULER_POLL_SEC + 5.0
    while time.monotonic() < quiet_deadline:
        assert len(_schedule_tasks(once_id)) == 1
        time.sleep(POLL_INTERVAL_SEC)
    assert _read_schedule(once_id) == fired
