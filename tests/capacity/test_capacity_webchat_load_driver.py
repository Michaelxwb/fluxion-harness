"""B-309：容量负载驱动与指标采集（TASK-109；设计 §2.5 验收条件 / §3.7 配置契约 / §4.3 分层验收与报告）。

真实边界（不 mock 任何服务、不用伪造成功回执）：

- **实际容量 harness/profile**：负载形状由锁定 YAML profile（`profiles/agent-capacity-webchat.example.yml`）
  驱动；受限规模运行显式登记为 `VERIFICATION`（全量 1000 用户验收由 TASK-116 用同一驱动执行，
  本文件不声称已做 1000 用户容量结论）。
- **真实 HTTP/SSE 负载**：消息经真实入口代理 → 真实 Gateway → 真实 Runtime → 真实 PG →
  TASK-106 真实模型探针子进程；SSE 经真实 socket 读 `message.delta`/`run.terminal` 帧。
- **真实指标**：PostgreSQL（连接/锁/WAL/库大小/运行状态并发）、四单元真实 `GET /metrics`
  （真实 HTTP 抓取）、驱动侧延迟样本与并发采样；模型探针控制面给出真实调用数与最大并发。
- **控制面独立探测**：取消（Gateway API-08）/确认（API-08 resume）/续租（Runtime API-17
  预占→续租→结算）各走独立请求，结局显式分类（含真实边界失败），不做选择性排除。

关键断言逐项对应 B-309 契约（成功、边界、失败分支与断言位置见各用例 docstring）。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import pytest

from tests.acceptance.capacity.delivery_harness import bind_probe_credential, set_probe_behavior
from tests.acceptance.capacity.execution_support import prepare_model_control
from tests.acceptance.capacity.stack import (
    UNITS,
    CapacityStack,
    acquire_datastore,
    query_value,
)
from tests.capacity.driver import (
    ChatCredential,
    ControlProbeKind,
    DriverError,
    FailureKind,
    LoadDriver,
    LoadReport,
    LoadScale,
    LoadTarget,
    ProbeOutcome,
    RunKind,
    TurnResult,
    UserPlan,
    _Admission,
    _StreamOutcome,
    plan_users,
)
from tests.capacity.metrics import (
    MetricsError,
    PostgresMetrics,
    parse_prometheus_text,
    percentile,
    summarize_latencies,
)
from tests.capacity.profile import load_profile, profile_hash
from tests.capacity.webchat_seed import SeededTenant, exchange_sessions, seed_console

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = Path(__file__).resolve().parent / "profiles" / "agent-capacity-webchat.example.yml"
#: 模型探针首块真实延迟：容量并发与取消探测都需要一个真实的在飞窗口（探针真实 sleep）。
PROBE_LATENCY_MS = 250
PROBE_KEY = "sk-capacity-load-driver"
#: 受限验证规模：6 用户 × 2 轮、ramp 2s、稳态 3s、思考时间按比例缩放（形状保持、显式登记）。
VERIFICATION_SCALE = LoadScale(
    # steady 给足 CI 负载余量：窗口只约束「所有轮次在 ramp+steady 内启动」，不是吞吐结论；
    # 1–3s 的窗口在 CI 上会被调度延迟打穿（实测偶发 steady_violations）。
    users=6, ramp_sec=2, steady_sec=10, turns_per_user=2, think_time_scale=0.05
)


# --------------------------------------------------------------------------------------
# 纯函数层：指标解析 / 分位数 / 负载计划（不依赖栈，毫秒级）
# --------------------------------------------------------------------------------------


def test_b309_prometheus_text_parser_reads_real_samples_and_rejects_malformed() -> None:
    """断言①：真实 Prometheus 文本解析（label/浮点/注释），坏输入显式失败、不静默回 0。"""
    text = "\n".join(
        [
            "# HELP gateway_sse_frames_total Public SSE frames by kind",
            "# TYPE gateway_sse_frames_total counter",
            'gateway_sse_frames_total{kind="event"} 17',
            'gateway_sse_frames_total{kind="heartbeat"} 3',
            'gateway_sse_ledger{scope="active_subscribers"} 2.0',
            "runtime_execution_slots 8",
            "",
        ]
    )
    samples = parse_prometheus_text(text, source="test:/metrics")
    assert len(samples) == 4, "注释行不产生样本"
    by_key = {(sample.name, tuple(sorted(sample.labels.items()))): sample.value for sample in samples}
    assert by_key[("gateway_sse_frames_total", (("kind", "event"),))] == 17.0
    assert by_key[("gateway_sse_frames_total", (("kind", "heartbeat"),))] == 3.0
    assert by_key[("gateway_sse_ledger", (("scope", "active_subscribers"),))] == 2.0
    assert by_key[("runtime_execution_slots", ())] == 8.0

    for broken in (
        "gateway_sse_frames_total{kind=\"event\"} not-a-number",
        "gateway_sse_frames_total{kind=\"event\"} nan",
        "gateway_sse_frames_total{kind=\"event\" 17",
        "gateway_sse_frames_total{kind=\"event\"} 17 extra",
    ):
        with pytest.raises(MetricsError):
            parse_prometheus_text(broken, source="test:/metrics")


def test_b309_percentiles_use_nearest_rank_and_refuse_empty_samples() -> None:
    """断言②：P95/P99 用最近秩（可复算），空样本显式失败（不伪造 0 延迟）。"""
    samples = [float(value) for value in range(1, 101)]  # 1..100
    assert percentile(samples, 0.50) == 50.0
    assert percentile(samples, 0.95) == 95.0
    assert percentile(samples, 0.99) == 99.0
    summary = summarize_latencies(samples)
    assert (summary.count, summary.p50, summary.p95, summary.p99, summary.maximum) == (
        100,
        50.0,
        95.0,
        99.0,
        100.0,
    )
    assert percentile([7.5], 0.99) == 7.5, "单样本任何分位都是它自己"

    with pytest.raises(MetricsError):
        percentile([], 0.95)
    with pytest.raises(MetricsError):
        summarize_latencies([])
    for bad in (0.0, 1.5, -0.1):
        with pytest.raises(MetricsError):
            percentile([1.0], bad)


def test_b309_plan_is_deterministic_and_samples_the_locked_profile() -> None:
    """断言③：计划是确定性的（无 RNG）、按锁定 profile 展开，并按 profile 分布取样。"""
    profile = load_profile(PROFILE_PATH)
    workload = profile.workload

    full = plan_users(workload)
    assert len(full) == workload.users == 1000, "无 scale 时按锁定 profile 展开全部用户"
    assert plan_users(workload) == full, "同一 profile 两次计划逐项相同（确定性，无 RNG）"

    scaled = plan_users(workload, scale=VERIFICATION_SCALE)
    assert len(scaled) == VERIFICATION_SCALE.users
    assert [plan.index for plan in scaled] == list(range(VERIFICATION_SCALE.users))
    offsets = [plan.start_offset_sec for plan in scaled]
    assert offsets == sorted(offsets), "ramp 按用户序号单调铺开"
    assert offsets[0] > 0.0, "首个用户不瞬间打满（ramp 起点真实错峰）"
    assert offsets[-1] <= VERIFICATION_SCALE.ramp_sec, "最后一个用户在 ramp 窗口内启动"
    assert all(len(plan.think_times_ms) == VERIFICATION_SCALE.turns_per_user for plan in scaled)
    assert all(len(plan.text_bytes) == VERIFICATION_SCALE.turns_per_user for plan in scaled)

    think = [plan.think_times_ms[0] for plan in scaled]
    assert len(set(think)) > 1, "思考时间按 profile 分布取样（不是常量冒充）"
    assert min(think) >= int(workload.input_distribution.think_time_ms.p50 * 0.05 * 0.9)
    assert max(think) <= int(workload.input_distribution.think_time_ms.max * 0.05 * 1.1)
    texts = [plan.text_bytes[0] for plan in scaled]
    assert len(set(texts)) > 1 and min(texts) >= 1, "正文大小同样按分布取样且非空"


def test_b309_acceptance_run_refuses_scaled_workload_and_verification_records_scale() -> None:
    """断言④：全量验收运行不得夹带缩放；受限运行必须显式登记 scale（不冒充 1000 用户结论）。"""
    profile = load_profile(PROFILE_PATH)
    target = LoadTarget(
        base_url="http://127.0.0.1:1",
        entry_id=str(uuid.uuid4()),
        sessions=(ChatCredential(cookie="unused", context=str(uuid.uuid4()), user_id="u"),),
        runtime_url="http://127.0.0.1:1",
        internal_token="unused",
    )
    # 构造期校验用例：这些路径不会发起任何查询，指标源只需给出真实结构。
    metrics = PostgresMetrics("postgresql+asyncpg://127.0.0.1:1/none", tenant_id="validation")
    with pytest.raises(DriverError, match="scale"):
        LoadDriver(
            target=target,
            profile=profile,
            run_kind=RunKind.ACCEPTANCE,
            scale=VERIFICATION_SCALE,
            metrics=metrics,
        )
    with pytest.raises(DriverError, match="scale"):
        LoadDriver(target=target, profile=profile, run_kind=RunKind.VERIFICATION, metrics=metrics)
    with pytest.raises(DriverError, match="think_time_scale"):
        LoadScale(users=1, ramp_sec=0, steady_sec=1, turns_per_user=1, think_time_scale=0.0)


# --------------------------------------------------------------------------------------
# 真实栈：种子数据（真实 PG 行 = 服务子进程读取的同一份库）
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CapacityHarness:
    """真实容量栈 + 本轮种子（入口必须在 Gateway 快照首次刷新前就位）。"""

    stack: CapacityStack
    seeded: SeededTenant


#: 负载用户数 + 1 份控制探测主体（探测 Run 不占负载用户的受理份额）。
LOAD_USERS = VERIFICATION_SCALE.users
SEEDED_USERS = LOAD_USERS + 1


@pytest.fixture(scope="module")
def capacity_harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CapacityHarness]:
    """四单元独立栈（TASK-107）：真实进程/共享卷/入口代理/模型探针；收尾只清本轮。

    顺序是真实约束：Gateway 的入口快照在启动时拉取、其后每 30s 刷新一次，所以种子（Agent/
    用户/网页入口）必须在 `stack.start()` 之前落进同一个库；模型凭据的连接地址要等探针起来，
    启动后再回填（Runtime 每次调用都向 Console 解析凭据，回填立即生效）。
    """
    datastore = acquire_datastore()
    stack = CapacityStack(
        root=tmp_path_factory.mktemp("capacity-load-driver"),
        profile=load_profile(PROFILE_PATH),
        datastore=datastore,
    )
    seeded = seed_console(
        datastore.database_url, stack.tenant_id, users=SEEDED_USERS, probe_key=PROBE_KEY,
        max_inflight=32, prefix="capacity", name="Capacity Load",
        entry_name="Capacity Webchat Entry", bot_prefix="capacity-webchat",
        runtime_config={"max_model_retries": 1},
    )
    prepare_model_control(stack.tenant_id, redis_url=datastore.redis_url)
    stack.start()
    try:
        bind_probe_credential(
            datastore.database_url, seeded.credential_id, f"{stack.model_probe.url}/v1"
        )
        yield CapacityHarness(stack=stack, seeded=seeded)
    finally:
        stack.teardown()


@pytest.fixture(scope="module")
def capacity_stack(capacity_harness: CapacityHarness) -> CapacityStack:
    return capacity_harness.stack


@pytest.fixture(scope="module")
def seeded_tenant(capacity_harness: CapacityHarness) -> SeededTenant:
    return capacity_harness.seeded


@pytest.fixture(scope="module")
def chat_sessions(capacity_harness: CapacityHarness) -> tuple[ChatCredential, ...]:
    """真实 Token 交换（经入口代理 → Console API-04）：每用户一份 CHAT Cookie 与上下文身份。"""
    credentials = exchange_sessions(capacity_harness.stack.proxy.url, capacity_harness.seeded)
    assert len(credentials) == SEEDED_USERS
    return credentials


@pytest.fixture(scope="module")
def load_run(
    capacity_harness: CapacityHarness, chat_sessions: tuple[ChatCredential, ...]
) -> LoadReport:
    """真实负载一次：受限规模 VERIFICATION（同一 report 供多条断言复用）。"""
    stack, seeded = capacity_harness.stack, capacity_harness.seeded
    probe = stack.model_probe
    set_probe_behavior(probe.url, {"latency_ms": PROBE_LATENCY_MS, "deltas": ["容量", "驱动"]})

    driver = LoadDriver(
        target=LoadTarget(
            base_url=stack.proxy.url,
            entry_id=str(seeded.entry_id),
            sessions=chat_sessions[:LOAD_USERS],
            control_session=chat_sessions[LOAD_USERS],
            runtime_url=stack.url_of("agent-runtime"),
            internal_token=stack.internal_token,
            model_probe_url=probe.url,
            notification_poll_sec=0.5,
            notification_page_size=20,
        ),
        profile=load_profile(PROFILE_PATH),
        run_kind=RunKind.VERIFICATION,
        scale=VERIFICATION_SCALE,
        metrics=PostgresMetrics(
            stack.database_url,
            tenant_id=stack.tenant_id,
            artifacts_root=stack.artifacts_root,
        ),
        unit_targets={unit: stack.urls_of(unit) for unit in UNITS},
        control_model_id=str(seeded.model_id),
        control_credential_id=str(seeded.credential_id),
    )
    return driver.run()


def test_b309_driver_produces_real_http_sse_load_and_collects_real_metrics(
    capacity_stack: CapacityStack, seeded_tenant: SeededTenant, load_run: LoadReport
) -> None:
    """断言⑤（成功分支）：真实 HTTP/SSE 负载按锁定 profile 产生，并采集真实指标。

    断言位置：admitted 数 = users×turns（真实 202）、SSE 首字含真实模型延迟、终态真实落库、
    模型探针真实调用与最大并发、四单元 /metrics 真实增量、PG 的 WAL/连接/锁/库大小与并发采样。
    """
    report = load_run
    profile = load_profile(PROFILE_PATH)
    assert report.run_kind is RunKind.VERIFICATION
    assert report.locked_profile_hash == profile_hash(profile), "报告锁定本次 profile 内容 hash"
    assert report.effective_users == VERIFICATION_SCALE.users
    assert report.effective_turns == VERIFICATION_SCALE.turns_per_user
    assert report.scale == VERIFICATION_SCALE, "受限规模显式登记，不冒充全量验收"

    assert report.attempts() == VERIFICATION_SCALE.users * VERIFICATION_SCALE.turns_per_user
    assert report.planned_attempts == report.attempts(), "计划轮次与实际尝试逐项一致（不丢样本）"
    assert report.steady_violations == (), "所有轮次都在 ramp+steady 窗口内启动"
    assert len(report.admitted()) == report.attempts(), "每一轮都拿到真实 202 受理"
    assert all(t.persisted_status == t.terminal_status == "COMPLETED" and t.completion_events == 1
               for t in report.turns)
    assert len(report.completed()) >= 1, "至少一轮真实执行到终态"
    assert report.failure_counts() == {FailureKind.ADMISSION_REJECTED.value: 1}, (
        "错误账目完整：12 轮全成功 + 唯一一次故意边界拒绝（不做选择性排除）"
    )

    admission = report.admission_latency()
    first_delta = report.first_delta_latency()
    assert admission is not None and admission.count == report.attempts()
    assert first_delta is not None and first_delta.count >= 1
    assert first_delta.p95 >= PROBE_LATENCY_MS, "首字测量包含真实模型首块延迟（不是假回执）"

    assert report.last_start_sec - report.first_start_sec >= VERIFICATION_SCALE.ramp_sec * 0.5, (
        "ramp 真实错峰（用户不是瞬间全部启动）"
    )
    assert report.wall_seconds() >= VERIFICATION_SCALE.ramp_sec

    _assert_persistence(capacity_stack, report)
    _assert_pg_samples(report)
    _assert_notifications_and_boundary(report)


def _assert_persistence(capacity_stack: CapacityStack, report: LoadReport) -> None:
    # 真实持久事实：终态与正文事件真的落在本栈 PG 上
    completed = query_value(
        capacity_stack.database_url,
        "SELECT count(*) FROM runtime.run_record WHERE tenant_id = $1 AND status = 'COMPLETED'",
        capacity_stack.tenant_id,
    )
    assert completed >= 1
    events = query_value(
        capacity_stack.database_url,
        "SELECT count(*) FROM runtime.canonical_event WHERE tenant_id = $1",
        capacity_stack.tenant_id,
    )
    assert events > 0, "真实事件写入（不是空跑）"

    # 真实推理并发与调用回执（模型探针控制面）
    probe = report.model_probe
    assert probe is not None
    assert probe.calls_after - probe.calls_before >= report.attempts(), "每次轮次都真实到达模型探针"
    assert probe.max_concurrency >= 1, "探针观测到真实在飞推理"
    assert probe.faults == {}, "未注入故障时探针故障计数为空"

    # 四单元 /metrics 真实增量（真实 HTTP 抓取，不是进程内记账）
    gateway_events = report.unit_metric_deltas["im-gateway"]['gateway_sse_frames_total{kind="event"}']
    assert gateway_events > 0, "Gateway 公开流真实下发事件帧"
    runtime_admissions = report.unit_metric_deltas["agent-runtime"][
        'run_admission_total{status="ACCEPTED"}'
    ]
    assert runtime_admissions >= report.attempts(), "Runtime 准入计数与真实受理一致"
    for unit in UNITS:
        assert report.unit_metric_deltas[unit], f"{unit} 的 /metrics 必须真实可抓取"



def _assert_pg_samples(report: LoadReport) -> None:
    # PG 指标：WAL 增长、连接、锁、库大小与并发采样
    assert report.wal_growth_bytes > 0, "真实写入必然增长 WAL"
    assert report.postgres_after.database_bytes > 0
    assert report.postgres_after.connections_total >= 1
    assert report.postgres_after.locks_granted >= 0
    assert report.postgres_after.locks_waiting == 0
    assert report.postgres_after.event_rows > 0, "真实事件行必须已持久化"
    assert report.postgres_after.event_bytes > 0, "事件表必须占用真实磁盘"
    assert report.postgres_after.connections_idle_in_transaction >= 0
    assert report.max_connections_total >= report.postgres_after.connections_total
    rate = report.postgres_rate()
    assert rate.commits_per_sec > 0, "真实写入窗口必然有提交"
    assert rate.wal_bytes_per_sec > 0, "真实写入窗口必然增长 WAL"
    assert report.samples, "并发采样序列非空"
    assert any(sample.connections_total >= 1 for sample in report.samples), "采样包含 PG 连接状态"
    assert any(sample.admitted_runs >= 1 for sample in report.samples), "采样观测到持久受理中的 Run"
    assert any(sample.running_runs >= 1 for sample in report.samples), "采样观测到真实执行中的 Run"
    assert any(sample.active_streams >= 1 for sample in report.samples), "采样观测到在飞 SSE 订阅"



def _assert_notifications_and_boundary(report: LoadReport) -> None:
    # 浏览器同形通知轮询：真实 CHAT 主体、带 page_size、游标不回退
    assert report.notification_polls, "负载期间必须有真实通知轮询样本"
    assert all(poll.http_status == 200 for poll in report.notification_polls), (
        "通知轮询必须全部成功（真实 200，不是伪造空页）"
    )
    assert all(poll.error == "" for poll in report.notification_polls)
    assert all(poll.page_size == 20 for poll in report.notification_polls)
    by_user: dict[int, list[int]] = {}
    for poll in report.notification_polls:
        by_user.setdefault(poll.user_index, []).append(poll.next_seq)
    assert all(values == sorted(values) for values in by_user.values()), "游标单调不回退"

    # 边界失败分类（故意非法会话提交）：显式类别 + 真实 HTTP 状态码
    boundary = report.boundary
    assert boundary is not None and boundary.failure is FailureKind.ADMISSION_REJECTED
    assert boundary.http_status is not None and 400 <= boundary.http_status < 500
    assert boundary.detail, "失败必须带可核对的细节（不静默吞掉）"


def test_b309_control_probes_cancel_and_renew_are_independent_and_classified(
    load_run: LoadReport,
) -> None:
    """断言⑥（边界分支）：取消/续租闭窗后独立探测，结局显式分类且真实生效。

    断言位置：两类探测各至少一次；取消在 PG 行上真实生效；
    续租核 epoch 且 `lease_until` 不缩短、结算落 SETTLED。
    """
    report = load_run
    probes = report.control_probes
    kinds = {probe.kind for probe in probes}
    assert kinds == {ControlProbeKind.CANCEL, ControlProbeKind.RENEW}, (
        "两类控制探测都必须真实执行（不是只跑其中一类）"
    )
    assert all(probe.latency_ms > 0 for probe in probes)
    assert all(probe.latency_ms < 15000 for probe in probes), "独立控制探测在预算内得到响应"
    assert all(
        probe.outcome in {ProbeOutcome.OK, ProbeOutcome.REJECTED} for probe in probes
    ), "控制探测的结局必须显式分类（超时/传输错误会被计为失败，不能冒充成功）"

    cancels = [probe for probe in probes if probe.kind is ControlProbeKind.CANCEL]
    assert cancels and all(probe.outcome is ProbeOutcome.OK for probe in cancels)
    cancelled = [
        probe
        for probe in cancels
        if probe.run_state is not None
        and (probe.run_state.cancel_requested or probe.run_state.status == "CANCELLED")
    ]
    assert cancelled, "取消必须在 PG 行上真实生效（cancel_requested 或 CANCELLED）"

    renews = [probe for probe in probes if probe.kind is ControlProbeKind.RENEW]
    assert renews and all(probe.outcome is ProbeOutcome.OK for probe in renews)
    for probe in renews:
        lease = probe.lease
        assert lease is not None
        assert lease.lease_until_after_epoch >= lease.lease_until_before_epoch, "续租不得缩短租约"
        assert lease.settled_state == "SETTLED", "结算落真实终态"

    assert all(
        probe.started_at >= report.finished_at for probe in probes
    ), "控制探测不得污染吞吐或数据库计量窗"


def _clock_driver(scale: LoadScale, *, timeout: float = 0.1) -> LoadDriver:
    sessions = tuple(ChatCredential("unused", str(uuid.uuid4()), str(i)) for i in range(scale.users))
    driver = LoadDriver(
        target=LoadTarget(
            base_url="http://127.0.0.1:1", entry_id=str(uuid.uuid4()), sessions=sessions,
            runtime_url="http://127.0.0.1:1", internal_token="unused", user_deadline_sec=timeout,
        ),
        profile=load_profile(PROFILE_PATH.with_name("agent-loop-intranet.yml")),
        scale=scale, run_kind=RunKind.VERIFICATION,
        metrics=PostgresMetrics("postgresql+asyncpg://127.0.0.1:1/load", tenant_id="clock"),
    )
    driver._clients = {i: driver._user_client(s) for i, s in enumerate(sessions)}
    driver._t0 = time.monotonic()
    return driver


@pytest.mark.parametrize("status", [429, 500, 502])
@pytest.mark.asyncio
async def test_admission_server_errors_are_not_quota_rejections(status: int) -> None:
    driver = _clock_driver(LoadScale(1, 0, 1, 1))
    await driver._clients[0].aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as client:
        outcome = await driver._submit_turn(client, driver._plan[0], 0, "chat")
    expected = FailureKind.ADMISSION_REJECTED if status == 429 else FailureKind.ADMISSION_ERROR
    assert outcome.failure == expected


def _frame(seq: int, run_id: str = "11111111-1111-1111-1111-111111111111") -> str:
    item = dict(id=run_id, seq=seq, entry_id=run_id, agent_id=run_id, conversation_id=run_id,
                run_id=run_id, kind="RUN_COMPLETED", summary="done", created_at="2026-12-27T00:00:00Z")
    return f'id: {seq}\nevent: notification\ndata: ' + json.dumps({"notification": item}) + '\n\n'


@pytest.mark.asyncio
async def test_live_notifications_require_ready_then_calibrate_before_delivery() -> None:
    driver = _clock_driver(LoadScale(1, 0, 1, 1))
    await driver._clients[0].aclose()
    driver._target = replace(driver._target, notification_transport="sse")
    run_id = str(uuid.uuid4())
    driver._inputs[0][0] = replace(driver._inputs[0][0], conversation_id=run_id,
                                   run_id=run_id, started_at=0, failure=None)
    requests: list[str] = []
    frames = _frame(1) + _frame(3, run_id) * 2 + _frame(4)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.raw_path.decode())
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, text="event: ready\ndata: {}\n\n" + frames)
        return httpx.Response(200, json={"data": {
            "items": [], "page": 1, "page_size": 20, "total": 0, "unread_count": 0,
            "next_seq": int(request.url.params["after_seq"]) + 1, "through_seq": 2,
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        probe = asyncio.create_task(driver._stream_notifications(client, driver._plan[0]))
        try:
            async with asyncio.timeout(1):
                await driver._await_notifications(0)
        finally:
            probe.cancel()
            with pytest.raises(asyncio.CancelledError):
                await probe
    assert requests == ["/api/v1/webchat/notifications/stream?after_seq=0&live=1",
                        "/api/v1/webchat/notifications?after_seq=0&page_size=20&page=1",
                        "/api/v1/webchat/notifications?after_seq=1&page_size=20&page=1"]
    assert [p.kind for p in driver._notification_polls] == ["ready", "initial", "disconnect", "frame"]
    assert driver._notification_polls[-1].started_at == driver._t0
    assert driver._notification_polls[-1].next_seq == 3
    assert driver._inputs[0][0].submit_to_notification_ms == driver._notification_polls[-1].latency_ms


def _slow_stream(monkeypatch: pytest.MonkeyPatch, driver: LoadDriver, slow: int) -> list[int]:
    submitted: list[int] = []

    async def conversation(client: httpx.AsyncClient) -> tuple[str, int, str]:
        return "conversation", 201, ""

    async def accept(
        client: httpx.AsyncClient, plan: UserPlan, turn: int, conversation_id: str,
    ) -> _Admission:
        submitted.append(plan.index)
        return _Admission(f"{plan.index}-{turn}", 1, None, 202)

    async def stream(client: httpx.AsyncClient, run_id: str, submitted_at: float) -> _StreamOutcome:
        if run_id == f"0-{slow}":
            await asyncio.Event().wait()
        return _StreamOutcome(1, 1, "COMPLETED")

    async def notifications(client: httpx.AsyncClient, plan: UserPlan) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(driver, "_create_conversation", conversation)
    monkeypatch.setattr(driver, "_submit_turn", accept)
    monkeypatch.setattr(driver, "_consume_stream", stream)
    monkeypatch.setattr(driver, "_poll_notifications", notifications)
    return submitted


@pytest.mark.parametrize("count", (3, 4))
@pytest.mark.asyncio
async def test_overall_timeout_preserves_every_logical_input(
    monkeypatch: pytest.MonkeyPatch, count: int,
) -> None:
    driver = _clock_driver(LoadScale(1, 0, 2, count))
    _slow_stream(monkeypatch, driver, slow=2)
    turns = await driver._drive_users()
    assert [(t.user_index, t.turn_index) for t in turns] == [(0, i) for i in range(count)]
    assert [t.run_id for t in turns[:3]] == ["0-0", "0-1", "0-2"]
    assert [t.terminal_status for t in turns[:2]] == ["COMPLETED"] * 2
    assert turns[2].failure == FailureKind.USER_DEADLINE_EXCEEDED
    assert turns[2].stream_ms and turns[2].stream_ms > 0
    if count == 4:
        assert turns[3].failure == FailureKind.NOT_SENT and turns[3].dispatched_at is None


@pytest.mark.asyncio
async def test_fixed_arrivals_with_blocked_first_request_and_backpressure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scale = LoadScale(3, 0, 2, 1, arrivals_per_sec=50, max_drift_ms=30)
    driver = _clock_driver(scale, timeout=0.25)
    submitted = _slow_stream(monkeypatch, driver, slow=0)
    turns = await driver._drive_users()
    assert submitted == [0, 1, 2]
    assert [t.planned_at for t in turns] == pytest.approx([0, 0.02, 0.04])
    assert turns[2].dispatched_at is not None and turns[2].dispatched_at < 0.2
    assert turns[0].failure == FailureKind.USER_DEADLINE_EXCEEDED
    assert turns[1].failure is None and turns[2].failure is None
    stalled = _clock_driver(scale)
    _slow_stream(monkeypatch, stalled, slow=-1)
    stalled._t0 -= 0.1
    assert all(t.backpressure for t in await stalled._drive_users())


@pytest.mark.asyncio
async def test_worker_claimable_backlog_and_same_owner_burst(
    capacity_stack: CapacityStack, seeded_tenant: SeededTenant,
) -> None:
    from tests.capacity.worker_load import WorkerLoad

    worker = WorkerLoad(capacity_stack.database_url, capacity_stack.redis_url,
                        capacity_stack.url_of("console-platform"), capacity_stack.internal_token,
                        capacity_stack.tenant_id, seeded_tenant.agent_id)
    owners = seeded_tenant.user_ids
    backlog = await worker.prepare(owners[:3], backlog=True, lead_sec=2)
    burst = await worker.prepare((owners[3], owners[3]), backlog=False, lead_sec=2)
    for batch in (backlog, burst):
        async with asyncio.timeout(45):
            rows = await worker.results(batch)
            while any(r.finished_ms is None and not r.skip_reason for r in rows):
                await asyncio.sleep(0.5)
                rows = await worker.results(batch)
        assert len(rows) == len(batch.ids)
        assert all(r.finished_ms is None or r.finished_ms >= 0 for r in rows)
        assert all(r.status == "COMPLETED" or r.skip_reason == "QUOTA" for r in rows)
        assert all(r.execution_id or r.skip_reason for r in rows)
        if batch.backlog:
            assert all(r.claim_ms is not None and r.claim_ms >= 0 for r in rows)


@pytest.mark.asyncio
async def test_same_inputs_closed_and_scheduled_exclude_slow_probe(
    capacity_stack: CapacityStack, seeded_tenant: SeededTenant, chat_sessions: tuple[ChatCredential, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stack = capacity_stack
    target = LoadTarget(
        base_url=stack.proxy.url, entry_id=str(seeded_tenant.entry_id), sessions=chat_sessions[:2],
        runtime_url=stack.url_of("agent-runtime"), internal_token=stack.internal_token,
        notification_transport="sse",
        control_session=chat_sessions[-1], control_start_sec=0, control_interval_sec=0, control_rounds=1,
    )
    original = LoadDriver._outside_probes
    probe_times: list[float] = []

    async def slow_probe(driver: LoadDriver) -> TurnResult:
        probe_times.append(time.monotonic())
        await asyncio.sleep(0.15)
        return await original(driver)

    monkeypatch.setattr(LoadDriver, "_outside_probes", slow_probe)
    reports = []
    for scale in (LoadScale(2, 0, 10, 1), LoadScale(2, 0, 10, 1, arrivals_per_sec=10, max_drift_ms=100)):
        driver = LoadDriver(
            target=target, profile=load_profile(PROFILE_PATH.with_name("agent-loop-intranet.yml")),
            scale=scale, run_kind=RunKind.VERIFICATION,
            metrics=PostgresMetrics(stack.database_url, tenant_id=stack.tenant_id),
        )
        report = await driver._run()
        assert report.finished_at <= probe_times[-1] <= time.monotonic() - 0.15
        assert all(t.failure is None and t.persisted_status == "COMPLETED" for t in report.turns)
        assert report.missing_notifications == 0
        for key, metric in report.notification_metrics().items():
            if key != "notification_poll_ms":
                assert metric is not None and metric.count == len(report.turns)
        reports.append([(t.user_index, t.turn_index, t.text_bytes) for t in report.turns])
    assert reports[0] == reports[1]


@pytest.mark.asyncio
async def test_notifications_only_advance_on_complete_new_business_frames() -> None:
    from tests.capacity.driver import notification_frames

    ready = "event: ready\ndata: {}\n\n: heartbeat\n\n"
    body = ready + _frame(7) + _frame(8) * 2 + _frame(9)[:-1]
    frames = [item async for item in notification_frames(httpx.Response(200, text=body), 7)]
    assert [item.seq if item else None for item in frames] == [None, 8]
    bad = ready + _frame(10).replace("id: 10", "id: 9")
    with pytest.raises(ValueError):
        _ = [item async for item in notification_frames(httpx.Response(200, text=bad), 7)]


def test_visible_probe_rejects_incomplete_snapshot_and_wrong_reply() -> None:
    from tests.capacity.driver import _VisibleReply

    reply = _VisibleReply()
    reply.consume("message.delta", 'data: {"data":{"text":"wrong"}}')
    assert not reply.matches("pong")
    reply.consume("message.snapshot", 'data: {"data":{"text":"pong","part_index":0,"part_count":2}}')
    assert not reply.matches("pong")
    reply.consume("message.snapshot", 'data: {"data":{"text":"","part_index":1,"part_count":2}}')
    assert reply.matches("pong")


@pytest.mark.asyncio
async def test_live_probe_requires_one_complete_idless_ready_before_business() -> None:
    from tests.capacity.driver import notification_frames

    ready = "event: ready\ndata: {}\n\n"
    for body in (_frame(8), ready + ready, "id: 9\n" + ready, ready.replace("{}", "null"), ready[:-1]):
        with pytest.raises(ValueError):
            _ = [item async for item in notification_frames(httpx.Response(200, text=body), 7)]
    frames = notification_frames(httpx.Response(200, text=ready + _frame(8)), 7)
    assert [item.seq if item else None async for item in frames] == [None, 8]
