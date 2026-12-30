"""容量工具脚本（`scripts/capacity/`）的单元契约。

真实边界：Prometheus 文本按生产线格式构造/解析（不 mock 解析器），ps 行取自真实 `ps` 输出形状。
PG 采样校准仅使用隔离测试库，反向负载使用独立监控连接的会话级临时表。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import asyncpg
import pytest
from muad_common import SharedSettings

from scripts.probe_runtime_pg import PgMonitor, PgSampleError, PgWindow, pg_monitor, top_statements
from tests.capacity.loop_comparison import Round, compare_sql_pairs, sql_noise
from tests.capacity.metrics import (
    MetricsError,
    PostgresMetrics,
    PrometheusSample,
    UnitMetricsSnapshot,
    aggregate_metric_deltas,
)
from tests.capacity.report import (
    EvidenceError,
    SqlInput,
    SqlResources,
    SqlResult,
    SqlWindow,
    verify_sql_window,
)

ROOT = Path(__file__).resolve().parents[2]
BOUNDS = (0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0)


def _load_script(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


diag = _load_script("capacity_diag_script", "scripts/capacity/diag.py")
loadgen = _load_script("capacity_loadgen_script", "scripts/capacity/loadgen.py")


def _suffix(bound: float) -> str:
    if bound < 1.0:
        micros = round(bound * 1_000_000)
        return f"{micros // 1000}ms" if micros % 1000 == 0 else f"{micros}us"
    return f"{bound:g}s"


def _histogram_text(family: str, observations: list[float], labels: str = "") -> str:
    """按生产线格式写一组累计桶（`<family>_le_<上界>` + `_sum` + `_count`）。"""
    lines = [f"# TYPE {family} histogram"]
    for bound in BOUNDS:
        count = sum(1 for value in observations if value <= bound)
        lines.append(f"{family}_le_{_suffix(bound)}{labels} {count}")
    lines.append(f"{family}_count{labels} {len(observations)}")
    lines.append(f"{family}_sum{labels} {sum(observations)}")
    return "\n".join(lines) + "\n"


def test_histogram_summary_recomputes_percentiles_from_cumulative_buckets() -> None:
    """累计桶 → P50/P95/mean：分位数取“累计 ≥ q×n 的最小上界”。"""
    observations = [0.005, 0.03, 0.7, 3.0]
    samples = diag.parse_metrics(_histogram_text("run_consume_seconds", observations))
    summary = diag.histogram_summary(samples, "run_consume_seconds")
    assert summary is not None
    assert summary.count == 4
    assert summary.p50 == pytest.approx(0.05)
    assert summary.p95 == pytest.approx(5.0)
    assert summary.mean == pytest.approx(sum(observations) / len(observations))


def test_histogram_summary_filters_by_label_and_rejects_ambiguous_dimensions() -> None:
    """多维度必须显式过滤：跨维度相加会把不同口径的桶混在一起。"""
    text = (
        _histogram_text("run_consume_seconds", [0.01, 0.02], '{stage="persist"}')
        + _histogram_text("run_consume_seconds", [1.0, 2.0], '{stage="wait"}')
    )
    samples = diag.parse_metrics(text)
    with pytest.raises(diag.DiagError, match="维度"):
        diag.histogram_summary(samples, "run_consume_seconds")
    persist = diag.histogram_summary(samples, "run_consume_seconds", labels={"stage": "persist"})
    wait = diag.histogram_summary(samples, "run_consume_seconds", labels={"stage": "wait"})
    assert persist is not None and wait is not None
    assert persist.p95 == pytest.approx(0.02)
    assert wait.p95 == pytest.approx(2.0)


def test_histogram_summary_returns_none_without_samples() -> None:
    """窗口内没有样本就返回 None，不拿 0 冒充。"""
    samples = diag.parse_metrics("some_other_metric 3\n")
    assert diag.histogram_summary(samples, "run_consume_seconds") is None


def test_parse_metrics_is_strict() -> None:
    """空文本、坏行、重复序列都显式失败（诊断工具不静默回 0）。"""
    with pytest.raises(diag.DiagError, match="为空"):
        diag.parse_metrics("  \n# only comments\n")
    with pytest.raises(diag.DiagError, match="不是合法样本行"):
        diag.parse_metrics("this is not a sample\n")
    duplicated = "x_count 1\nx_count 1\n"
    with pytest.raises(diag.DiagError, match="重复"):
        diag.parse_metrics(duplicated)


def test_parse_ps_line_maps_uvicorn_processes_to_units() -> None:
    """真实 `ps -eo pid,pcpu,rss,etime,command` 输出形状：只认本栈 uvicorn 进程。"""
    line = (
        "  42012  60.2  92528       00:00 /repo/.venv/bin/python3 -m uvicorn "
        "muad_agent_runtime.main:app --host 127.0.0.1 --port 49450 --log-level error"
    )
    assert diag.parse_ps_line(line) == (42012, 60.2, "runtime")
    assert diag.parse_ps_line("  1  0.0  100 00:01 /bin/zsh -c grep -E uvicorn") is None
    assert diag.parse_ps_line("  PID %CPU RSS ELAPSED COMMAND") is None


def _config(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "base_url": "http://127.0.0.1:8003",
        "entry_id": "0b8e3a52-3f6e-4a5a-9c62-0a7b1f2f0d11",
        "runtime_url": "http://127.0.0.1:8001",
        "internal_token": "internal",
        "database_url": "postgresql+asyncpg://muad:pw@127.0.0.1:5432/muad",
        "tenant_id": "tenant-a",
        "users": [
            {"user_id": "6f1f0f36-6a36-4a3f-9f4d-8f0a1f6b2c01", "token": "t1"},
            {"user_id": "6f1f0f36-6a36-4a3f-9f4d-8f0a1f6b2c02", "token": "t2"},
        ],
        "scale": {"users": 2, "ramp_sec": 0, "steady_sec": 10, "turns_per_user": 1},
    }
    return {**base, **overrides}


def _write(tmp_path: Path, payload: dict[str, object]) -> Path:
    target = tmp_path / "load.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


def _metric_snapshot(base_url: str, admissions: float) -> UnitMetricsSnapshot:
    return UnitMetricsSnapshot(
        unit="agent-runtime",
        base_url=base_url,
        scraped_at=0.0,
        samples=(
            PrometheusSample(
                name="run_admission_total",
                labels={"status": "ACCEPTED"},
                value=admissions,
            ),
        ),
    )


def test_aggregate_metric_deltas_sums_replica_counters() -> None:
    """多副本各自计数：增量必须按副本相加，才等于入口分流后的总受理数。"""
    before = [_metric_snapshot("http://runtime-0:8001", 3), _metric_snapshot("http://runtime-1:8001", 5)]
    after = [_metric_snapshot("http://runtime-0:8001", 8), _metric_snapshot("http://runtime-1:8001", 9)]
    deltas = aggregate_metric_deltas(before, after)
    assert deltas['run_admission_total{status="ACCEPTED"}'] == pytest.approx(9.0)


def test_aggregate_metric_deltas_rejects_replica_set_change() -> None:
    """副本集合在前后两次抓取间变化（换端口/增减副本）时显式失败，不静默漏算。"""
    before = [_metric_snapshot("http://runtime-0:8001", 3)]
    after = [
        _metric_snapshot("http://runtime-0:8001", 4),
        _metric_snapshot("http://runtime-1:8001", 1),
    ]
    with pytest.raises(MetricsError, match="副本集合"):
        aggregate_metric_deltas(before, after)


def test_normalize_unit_targets_accepts_single_and_multiple_replicas() -> None:
    """配置边界：单地址写字符串、多副本写列表；空列表/非 http 显式失败。"""
    assert loadgen.normalize_unit_targets({"agent-runtime": "http://runtime-0:8001"}) == {
        "agent-runtime": ("http://runtime-0:8001",)
    }
    assert loadgen.normalize_unit_targets(
        {"agent-runtime": ["http://runtime-0:8001", "http://runtime-1:8001"]}
    ) == {"agent-runtime": ("http://runtime-0:8001", "http://runtime-1:8001")}
    with pytest.raises(loadgen.LoadgenError, match="地址"):
        loadgen.normalize_unit_targets({"agent-runtime": []})
    with pytest.raises(loadgen.LoadgenError, match="地址"):
        loadgen.normalize_unit_targets({"agent-runtime": ["runtime:8001"]})


def test_load_config_accepts_minimal_valid_payload(tmp_path: Path) -> None:
    """合法配置原样通过：凭据只来自文件，不引入仓库内默认值。"""
    config = loadgen.load_config(_write(tmp_path, _config()))
    assert config["scale"]["users"] == 2
    assert len(config["users"]) == 2


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"tenant_id": None}, "tenant_id"),
        ({"users": None, "sessions": None}, "users 与 sessions"),
        (
            {"users": [{"user_id": "6f1f0f36-6a36-4a3f-9f4d-8f0a1f6b2c01", "token": "t"}]},
            "凭据只有",
        ),
        (
            {"users": [{"user_id": "not-a-uuid", "token": "t"}, {"user_id": "x", "token": "t"}]},
            "UUID",
        ),
        ({"scale": {"users": 2, "ramp_sec": 0, "steady_sec": 0, "turns_per_user": 1}}, "steady_sec"),
    ],
)
def test_load_config_rejects_invalid_payloads(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    """配置缺陷显式失败：不会带着错误规模/凭据发起一次“看似有效”的负载。"""
    payload = _config(**overrides)
    if overrides.get("tenant_id", "") is None:
        payload.pop("tenant_id")
    with pytest.raises(loadgen.LoadgenError, match=message):
        loadgen.load_config(_write(tmp_path, payload))


_RESOURCES = SqlResources(1, 2, 4_000, 3, 0, 1, 0, 0, False)


def _sql_window(
    plan: list[SqlInput], issued: list[SqlResult], resources: SqlResources = _RESOURCES,
) -> SqlWindow:
    from tests.capacity.test_capacity_webchat_baseline import _closing_edge, _edge

    before = _edge()
    pg = PgWindow(before, 10, 10.5, _closing_edge(before))
    return verify_sql_window(pg, plan, issued, resources, expected_calls=1, explained_block_gap=0)


@pytest.mark.unit
def test_sql_window_checks_each_issue_and_keeps_failed_costs() -> None:
    page = SqlInput("p", "page", 200, "ordered-empty-page")
    result = SqlResult("p", 10, 10.2, 200, page.digest, ())
    plan = [page, replace(page, token="q", digest="ordered-full-page")]
    other = replace(result, token="q", digest=plan[1].digest, retries=1)
    complete = _sql_window(plan, [other, result])
    assert complete.blocks_per_correct == 25.5 and complete.blocks_per_second == 102
    assert complete.checked_round().succeeded == 2 and complete.issued[0].retries == 1
    assert complete.accounting["retries"] == 1
    for missing in ([result], [result, result]):
        with pytest.raises(ValueError, match="重复"):
            _sql_window(plan, missing)
    with pytest.raises(EvidenceError, match="超出"):
        _sql_window(plan, [result, replace(other, finished_at=10.51)])
    for bad in (replace(other, digest=page.digest), replace(other, failure="timeout"),
                replace(other, failure="failed"), replace(other, effects=None)):
        partial = _sql_window(plan, [result, bad])
        assert partial.incorrect == ("q",) and partial.blocks_per_correct == 51
        assert partial.accounting["timeout"] == int(bad.failure == "timeout")
        assert partial.accounting["unknown_effects"] == int(bad.effects is None)
        assert _sql_window(plan[1:], [bad]).blocks_per_correct is None
        with pytest.raises(EvidenceError, match="incorrect"):
            partial.checked_round()
    mixed = _sql_window([page, replace(plan[1], kind="replay")], [result, other])
    assert mixed.blocks_per_correct == 25.5 and mixed.blockers == ("mixed",)
    for invalid in (replace(_RESOURCES, app_cpu_ms=None), replace(_RESOURCES, memory_disk=True)):
        with pytest.raises(EvidenceError):
            _sql_window([page], [result], invalid).checked_round()


@pytest.mark.unit
def test_sql_window_checks_first_receipt_terminal_and_side_effects() -> None:
    run = SqlInput("r", "run", 200, "output", ("execution",), first=True)
    row = SqlResult("r", 10, 10.25, 200, run.digest, run.effects, tenant="a", ref="id",
                    visible="COMPLETED", persisted="COMPLETED", terminals=1, first_ms=25)
    assert _sql_window([run], [row]).checked_round().first_ms == (25,)
    for bad in (replace(row, terminals=2), replace(row, persisted=None),
                replace(row, visible="FAILED"), replace(row, first_ms=None)):
        assert not _sql_window([run], [bad]).correct
    duplicate = _sql_window([run, replace(run, token="s")], [row, replace(row, token="s")])
    assert not duplicate.correct
    task = SqlInput("t", "task", 200, "queued", ("receipt", "execution", "queued", "wake"))
    queued = SqlResult("t", 10, 10.1, 200, task.digest, task.effects, tenant="a", ref="id",
                       visible="QUEUED")
    assert _sql_window([task], [queued]).correct == 1
    extra = _sql_window([task], [replace(queued, effects=task.effects + ("wake",))])
    assert not extra.correct and extra.accounting["excess_effects"] == 1
    finish = replace(task, kind="task_complete", effects=(*task.effects, "claim", "complete"))
    done = replace(queued, effects=finish.effects, visible="COMPLETED", persisted="COMPLETED",
                   terminals=1, live_leases=0)
    assert not _sql_window([finish], [queued]).correct
    assert not _sql_window([finish], [replace(done, live_leases=1)]).correct
    assert _sql_window([finish], [done]).correct == 1
    for item in (replace(task, kind="replay", effects=()),
                 SqlInput("t", "reject", 409, "conflict", code="IDEMPOTENCY_MISMATCH")):
        ok = replace(queued, effects=(), digest=item.digest, code=item.code, http=item.http)
        assert _sql_window([item], [ok]).correct == 1
        for wrong in (replace(ok, digest="new"), replace(ok, effects=("wake",)), replace(ok, code="x")):
            assert not _sql_window([item], [wrong]).correct
    cycle = SqlInput("t", "cycle", None, "all-gauges")
    gauges = replace(queued, effects=(), http=None, digest=cycle.digest)
    assert not _sql_window([cycle], [gauges]).correct
    assert _sql_window([cycle], [replace(gauges, published=True)]).correct == 1


@pytest.mark.unit
def test_sql_pairs_recompute_pooled_tails_and_stratify_whole_rounds() -> None:
    # AB 每对节省 50%，BA 每对节省 25%。分层后每次重采样均为 37.5%。
    base = Round(100, 2, 1200, (10,) * 100, (4,) * 100)
    slow = replace(base, samples=(20,) * 100)
    candidate = Round(100, 1, 600, (8,) * 100, (2,) * 100)
    pairs = [(slow if i == 0 else base, replace(candidate, logical_blocks=600 if i < 3 else 900), i < 3)
             for i in range(6)]
    noise = sql_noise([(left, left, order) for left, _, order in pairs])
    result = compare_sql_pairs(pairs, noise, must_reduce=True)
    assert result.draws == 10_000 and result.seed == 20261228
    blocks = result.metrics["blocks"]
    assert blocks.accepted and blocks.lower == blocks.improvement == .375
    assert (blocks.ab, blocks.ba) == (.5, .25)
    assert result.metrics["rate"].lower == 1
    assert result.metrics["first_p95"].lower == .5
    tail = result.metrics["p95"]
    assert tail.accepted and tail.baseline == 20 and tail.improvement == .6 and tail.lower == .2
    assert not result.metrics["p99"].sufficient and not result.metrics["p99"].accepted
    with pytest.raises(ValueError, match="六对"):
        sql_noise(pairs[:-1])
    with pytest.raises(ValueError, match="每序"):
        compare_sql_pairs([*pairs[:5], pairs[0]], noise, must_reduce=True)
    with pytest.raises(ValueError, match="首段"):
        sql_noise([(base, replace(candidate, first_ms=()), True)] * 6)


@pytest.mark.unit
def test_sql_pairs_refuse_order_bias_zero_baseline_and_noise_traps() -> None:
    base = Round(500, 2, 1_000, (0,) * 500)
    aa = [(base, replace(base, logical_blocks=1_025 if i == 0 else 990), i < 3) for i in range(6)]
    noise = sql_noise(aa)
    assert noise["blocks"].p95 == pytest.approx(.025)
    assert not noise["p95"].relative
    ab = [(base, replace(base, logical_blocks=500 if i < 3 else 1_100, samples=(2,) * 500), i < 3)
          for i in range(6)]
    result = compare_sql_pairs(ab, noise, must_reduce=True)
    assert result.metrics["blocks"].lower == pytest.approx(.2) and not result.metrics["blocks"].accepted
    assert result.metrics["p99"].improvement == -2 and not result.metrics["p99"].accepted
    almost = [(base, replace(base, logical_blocks=990), i < 3) for i in range(6)]
    cycles = compare_sql_pairs(almost, sql_noise(aa, background=True), must_reduce=True, background=True)
    assert set(cycles.metrics) == {"rate", "blocks", "blocks_per_second"}
    assert not cycles.metrics["blocks"].accepted and not cycles.metrics["blocks_per_second"].accepted
    with pytest.raises(ValueError, match="零基数"):
        sql_noise([*aa[:-1], (replace(base, samples=(1,) * 500), base, False)])


@pytest.mark.unit
def test_sql_pairs_weight_cost_and_rate_by_complete_windows() -> None:
    small = Round(10, 1, 100, (1,) * 10)
    big = Round(90, 9, 900, (2,) * 90)
    aa = [(small, small, True), (big, big, False)] * 3
    pairs = [(small, replace(small, seconds=2, logical_blocks=120), True),
             (big, replace(big, seconds=6, logical_blocks=480), False)] * 3
    result = compare_sql_pairs(pairs, sql_noise(aa), must_reduce=False)
    assert result.metrics["rate"].baseline == 10 and result.metrics["rate"].candidate == 12.5
    assert result.metrics["blocks"].candidate == 6 and result.metrics["blocks"].lower == .4
    assert not result.metrics["rate"].accepted and not result.metrics["blocks"].accepted
    assert result.metrics["p50"].sufficient and not result.metrics["p95"].sufficient


def _isolated_dsn() -> str:
    dsn = SharedSettings().require_database_url().replace("postgresql+asyncpg://", "postgresql://")
    if "/muad_tst_" not in dsn and "/muad_acc_" not in dsn:
        raise AssertionError("PG 校准必须使用自动克隆的隔离库")
    return dsn


@pytest.mark.integration
@pytest.mark.parametrize("database", [None, "postgres"], ids=["business", "monitor"])
async def test_pg_sampling_attributes_known_io_only_to_business_database(database: str | None) -> None:
    dsn = _isolated_dsn()
    metrics = PostgresMetrics(dsn, tenant_id="capacity-calibration")
    workload = await asyncpg.connect(dsn, database=database)
    try:
        await workload.execute("CREATE TEMPORARY TABLE capacity_calibration (n integer)")
        # 仅在监控库施压时，目标库已无业务连接，按闭池协议核对两个边界。
        async with metrics.measure(business_connections=None if database is None else ()) as sample:
            await workload.execute("INSERT INTO capacity_calibration SELECT generate_series(1, $1::int)", 11)
            assert await workload.fetchval("SELECT count(*) FROM capacity_calibration") == 11
            activity = await metrics.sample(sample.monitor)
            assert activity.connections_total == (1 if database is None else 0)
            await workload.close()
    finally:
        if not workload.is_closed():
            await workload.close()
    assert sample.monitor.connection.is_closed()
    window = sample.window()
    assert window.before.target_oid == window.after.target_oid == sample.monitor.target.oid
    assert window.before.flushed_at < window.started_at < window.finished_at <= window.after.flush_started_at
    delta = window.delta()
    if database is None:
        assert delta.counters.xact_commit >= 2
        assert delta.counters.tup_inserted >= 11
        assert delta.counters.logical_blocks > 0
        if delta.statement_calls is not None:
            assert delta.statement_calls >= 2
    else:
        assert window.before.flushed_connections == window.after.flushed_connections == 0
        assert delta.counters.logical_blocks == delta.counters.xact_commit == 0
        assert delta.counters.tup_inserted == 0
        assert delta.statement_calls in (None, 0)


@pytest.mark.integration
async def test_pg_two_idle_windows_exclude_sampler_queries_and_reject_business_reads() -> None:
    metrics = PostgresMetrics(_isolated_dsn(), tenant_id="capacity-calibration")
    for _ in range(2):
        # 空池可逐边界证明没有业务连接。诊断模式的延迟刷新会计入窗外 autovacuum 扫描。
        async with metrics.measure(business_connections=()) as sample:
            assert (await metrics.sample(sample.monitor)).connections_total == 0
            with pytest.raises(MetricsError, match="窗内"):
                metrics.snapshot()
            with pytest.raises(MetricsError, match="窗内"):
                metrics.run_state("no-query")
            with pytest.raises(MetricsError, match="窗内"):
                await metrics.replay_runs([], [])
        window = sample.window()
        assert window.before.flushed_connections == window.after.flushed_connections == 0
        delta = window.delta()
        assert delta.counters.logical_blocks == 0
        assert delta.counters.xact_commit == delta.counters.xact_rollback == 0
        assert delta.statement_calls in (None, 0)


@pytest.mark.integration
async def test_pg_target_mismatch_closes_monitor_and_failed_round_keeps_redacted_edges() -> None:
    dsn = _isolated_dsn()
    metrics = PostgresMetrics(dsn, tenant_id="capacity-calibration")
    with pytest.raises(RuntimeError, match="private-marker"):
        async with metrics.measure() as sample:
            raise RuntimeError("private-marker")
    assert sample.monitor.connection.is_closed()
    failed, = metrics.failed_windows
    assert failed.before is not None and failed.after is not None
    assert failed.reason == "RuntimeError" and "private-marker" not in repr(failed)
    async with pg_monitor(dsn) as monitor:
        wrong = PgMonitor(monitor.connection, replace(monitor.target, oid=monitor.target.oid + 1))
        with pytest.raises(PgSampleError, match="目标库"):
            await wrong.counters()
        top = await top_statements(monitor, limit=3, order_by="total")
        if top is not None:
            assert top and all("query" not in row.keys() for row in top)
    with pytest.raises(PgSampleError, match="不同"):
        async with pg_monitor(dsn, monitor.target.name):
            pytest.fail("业务库不得兼任监控库")


@pytest.mark.integration
async def test_pg_lock_waits_cover_target_sessions_without_printing_sql() -> None:
    dsn = _isolated_dsn()
    metrics = PostgresMetrics(dsn, tenant_id="capacity-calibration")
    owner = await asyncpg.connect(dsn)
    try:
        waiter = await asyncpg.connect(dsn)
        try:
            async with pg_monitor(dsn) as monitor:
                async with owner.transaction():
                    sql = "SELECT pg_advisory_xact_lock($1::bigint)"
                    await owner.execute(sql, 502)
                    pending = asyncio.create_task(waiter.execute(sql, 502))
                    async with asyncio.timeout(3):
                        while True:
                            await asyncio.sleep(0.05)
                            activity = await metrics.sample(monitor)
                            if activity.locks_waiting:
                                break
                await pending
                assert activity.connections_waiting == 1
                assert activity.locks_granted > 0
                assert activity.connections_idle_in_transaction == 1
                assert activity.idle_in_tx_queries
                assert "pg_advisory" not in repr(activity.idle_in_tx_queries)
        finally:
            await waiter.close()
    finally:
        await owner.close()


def test_thread_cpu_profile_excludes_sleep_and_does_not_export_paths(tmp_path: Path) -> None:
    import os
    import subprocess

    command = "import scripts.capacity.profile_hook, time; time.sleep(.2); sum(x*x for x in range(700000))"
    env = dict(os.environ, MUAD_PROFILE_MODULE="time", MUAD_PROFILE_ENGINE="cpu",
               MUAD_PROFILE_DIR=str(tmp_path), MUAD_PROFILE_DUMP_SEC="0")
    subprocess.run([sys.executable, "-c", command], env=env, check=True)
    data = json.loads(next(tmp_path.glob("time-*.txt")).read_text())
    assert 0 < sum(value[0] for value in data["stages"].values()) <= data["thread_ms"] < 180
    assert data["pid"] > 0 and data["elapsed_ms"] >= 200
    assert "/" not in json.dumps(data)
