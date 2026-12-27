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

from scripts.probe_runtime_pg import PgMonitor, PgSampleError, pg_monitor, top_statements
from tests.capacity.metrics import (
    MetricsError,
    PostgresMetrics,
    PrometheusSample,
    UnitMetricsSnapshot,
    aggregate_metric_deltas,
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
        async with metrics.measure() as sample:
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
        assert delta.counters.logical_blocks == delta.counters.xact_commit == 0
        assert delta.counters.tup_inserted == 0
        assert delta.statement_calls in (None, 0)


@pytest.mark.integration
async def test_pg_two_idle_windows_exclude_sampler_queries_and_reject_business_reads() -> None:
    metrics = PostgresMetrics(_isolated_dsn(), tenant_id="capacity-calibration")
    for _ in range(2):
        async with metrics.measure() as sample:
            assert (await metrics.sample(sample.monitor)).connections_total == 0
            with pytest.raises(MetricsError, match="窗内"):
                metrics.snapshot()
            with pytest.raises(MetricsError, match="窗内"):
                metrics.run_state("no-query")
            with pytest.raises(MetricsError, match="窗内"):
                await metrics.replay_runs([], [])
        delta = sample.window().delta()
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
