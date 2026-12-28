"""容量基线 —— SLO 判定、PG 速率/状态对账与专项窗口校准。

真实边界：
- 纯函数测试使用采样结构验证判定，专项校准在真实独立 PostgreSQL 库核对。
- 断言的阈值来自 profile 或场景契约（S-16/S-17/S-18），不在用例里另立默认值。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic

import asyncpg
import pytest

from scripts.capacity.loadgen import _print_summary, summarize_report
from scripts.probe_runtime_pg import (
    PgCounters,
    PgEdge,
    PgSampleError,
    PgWindow,
    StatementTotals,
    pg_connection,
    pg_monitor,
)
from tests.acceptance.datastores import clone_datastore, drop_datastore
from tests.capacity.driver import FailureKind, LoadReport, NotificationPoll, RunKind, TurnResult
from tests.capacity.metrics import (
    LatencySummary,
    MetricsError,
    PostgresMetrics,
    PostgresSnapshot,
    postgres_rate,
)
from tests.capacity.profile import load_profile
from tests.capacity.report import EvidenceError, _latency_evidence
from tests.capacity.slo import (
    SloInput,
    SloThresholds,
    evaluate_slo,
    require_slo,
    thresholds_from_profile,
)


def _latency(p95: float, p99: float | None = None) -> LatencySummary:
    return LatencySummary(
        count=100,
        p50=p95 / 2,
        p95=p95,
        p99=p99 if p99 is not None else p95 * 1.2,
        maximum=p95 * 2,
    )


def _input(**overrides: object) -> SloInput:
    values: dict[str, object] = {
        "admission": _latency(400, 1200),
        "first_delta": _latency(1000),
        "system_error_ratio": 0.0,
        "pool_timeouts": 0,
        "attempts": 100,
        "planned_attempts": 100,
        "steady_violations": 0,
        "max_connections_total": 80,
        "max_idle_in_tx": 4,
    }
    values.update(overrides)
    return SloInput(**values)  # type: ignore[arg-type]


PROFILE = load_profile(
    "tests/capacity/profiles/agent-capacity-webchat.example.yml"
)


def test_slo_evaluation_passes_when_every_real_sample_is_within_profile() -> None:
    """S-17 口径：profile 的 P95/P99/首字/错误率全部满足，且无 pool timeout。"""
    checks = evaluate_slo(_input(), thresholds_from_profile(PROFILE))
    assert checks, "至少产出一条可复核的 SLO 判定"
    assert all(check.ok for check in checks), [check for check in checks if not check.ok]
    require_slo(checks)


def test_slo_evaluation_reports_each_breach_instead_of_stopping_at_the_first() -> None:
    """S-16/S-18：任一指标越界都显式列出（不因第一条失败掩盖其余指标）。"""
    data = _input(
        admission=_latency(900, 2000),
        first_delta=_latency(2600),
        system_error_ratio=0.02,
        pool_timeouts=3,
        attempts=99,
        planned_attempts=100,
        steady_violations=1,
        max_connections_total=140,
        max_idle_in_tx=21,
    )
    checks = evaluate_slo(
        data,
        SloThresholds(
            admission_p95_ms=500,
            admission_p99_ms=1500,
            first_delta_p95_ms=1200,
            max_system_error_ratio=0.01,
            max_connections_total=120,
            max_idle_in_tx=20,
        ),
    )
    failed = {check.name for check in checks if not check.ok}
    assert {
        "admission_p95_ms",
        "admission_p99_ms",
        "first_delta_p95_ms",
        "system_error_ratio",
        "pool_timeouts",
        "attempts",
        "steady_violations",
        "max_connections_total",
        "max_idle_in_tx",
    } <= failed
    with pytest.raises(AssertionError, match="SLO"):
        require_slo(checks)


def test_slo_refuses_missing_latency_samples_instead_of_treating_them_as_zero() -> None:
    """没有真实样本就不给 pass：缺 admission/首字样本显式失败。"""
    checks = evaluate_slo(
        _input(admission=None, first_delta=None),
        thresholds_from_profile(PROFILE),
    )
    failed = {check.name for check in checks if not check.ok}
    assert {"admission_p95_ms", "first_delta_p95_ms"} <= failed


def _edge() -> PgEdge:
    return PgEdge(
        target_oid=42, server_started_us=100, stats_reset_us=None,
        flush_started_at=8.0, flushed_at=9.5, observed_at=10.0,
        counters=PgCounters(
            xact_commit=1000, xact_rollback=1, blks_hit=100, blks_read=50, temp_bytes=10,
            tup_returned=0, tup_fetched=0, tup_inserted=0, tup_updated=0, tup_deleted=0,
            deadlocks=0, wal_instance_bytes=4096,
        ),
        statements=StatementTotals(
            10, 4.0, 100, 0, plans=1, total_plan_ms=0.5, shared_blks_hit=100,
            shared_blks_read=50, temp_blks_read=0, temp_blks_written=0,
            wal_bytes=100, tracking_plans=True,
        ),
        flushed_connections=0,
    )


def _closing_edge(before: PgEdge) -> PgEdge:
    return replace(
        before,
        flush_started_at=10.5, flushed_at=11.7, observed_at=12.0,
        counters=replace(
            before.counters, xact_commit=1400, blks_hit=150, blks_read=51, wal_instance_bytes=13096,
        ),
        statements=StatementTotals(
            11, 6.0, 100, 0, plans=2, total_plan_ms=0.75, shared_blks_hit=150,
            shared_blks_read=51, temp_blks_read=2, temp_blks_written=3,
            wal_bytes=150, tracking_plans=True,
        ),
    )


def _snapshot() -> PostgresSnapshot:
    return PostgresSnapshot(
        edge=_edge(), observed_at=8.0, server_time=datetime(2026, 1, 1, tzinfo=UTC),
        connections_total=40, connections_active=4, locks_granted=10, locks_waiting=0,
        database_bytes=1024, runs_by_status={}, waiting_runs=0, running_runs=0,
        event_rows=200, event_bytes=4096, connections_idle=30,
        connections_idle_in_transaction=2, connections_waiting=0,
    )


def _load(*turns: TurnResult) -> LoadReport:
    before = _snapshot()
    return LoadReport(
        RunKind.VERIFICATION, "fixture", None, 1, 0, 1, len(turns), 10, 10.5, 0, 0, turns, None,
        (), (), before, replace(before, edge=_closing_edge(before.edge)), 9000, {}, None,
    )


_OK = TurnResult(0, 0, "chat", "a", 32, 0, 10, 20, 30, "COMPLETED", 1, 202, None,
                 persisted_status="COMPLETED", completion_events=1)


@pytest.mark.parametrize("status,count", [(None, 0), ("FAILED", 1), ("COMPLETED", 0), ("COMPLETED", 2)])
def test_success_requires_matching_durable_terminal(status: str | None, count: int) -> None:
    bad = replace(_OK, turn_index=1, run_id="b", admission_ms=100, persisted_status=status,
                  completion_events=count)
    load = _load(_OK, bad)
    result = summarize_report(load)
    assert result["system_error_ratio"] == 0.5 and result["attempts"] == 2
    assert result["completed"] == 1 and result["arrivals"][1]["completion_events"] == count
    assert result["arrivals"][1]["admission_ms"] == 100
    assert result["admission"]["p95"] == 10 and result["first_delta"]["count"] == 1
    assert result["failures"] == {"TERMINAL_MISMATCH": 1}
    assert {e.metric: e.samples_ms for e in _latency_evidence(load)} == {
        "admission_ms": (10,), "first_delta_ms": (20,), "stream_ms": (30,),
    }


def test_duplicate_run_or_late_completion_never_rescues_a_failure() -> None:
    duplicate = _load(_OK, replace(_OK, turn_index=1))
    assert not duplicate.completed() and duplicate.system_error_ratio() == 1
    late = _load(replace(_OK, failure=FailureKind.SSE_TIMEOUT))
    assert not late.completed() and late.failure_counts() == {"SSE_TIMEOUT": 1}
    assert not _latency_evidence(late)


def test_empty_snapshot_does_not_count_as_a_delivered_notification() -> None:
    initial = NotificationPoll(0, 10, 12, 200, 20, 0, 0, "", "initial")
    report = replace(_load(_OK), notification_polls=(initial,), notification_transport="sse")
    assert report.notification_latency() is None
    assert summarize_report(report)["notification_snapshot_ms"]["p95"] == 12
    assert report.missing_notifications == 1
    _print_summary(summarize_report(report))
    with pytest.raises(EvidenceError, match="通知"):
        _latency_evidence(report)


@pytest.mark.unit
def test_postgres_rate_uses_real_elapsed_time_and_never_divides_by_zero() -> None:
    before = _snapshot()
    after = replace(before, edge=_closing_edge(before.edge), connections_total=42, event_rows=260)
    rate = postgres_rate(before, after)
    assert (rate.elapsed_sec, rate.commits_per_sec, rate.wal_bytes_per_sec) == (2.0, 200.0, 4500.0)
    assert (rate.event_rows_per_sec, rate.connections_delta) == (30.0, 2)
    assert rate.delta.counters.blks_hit == 50
    assert rate.delta.counters.blks_read == 1
    assert rate.delta.counters.logical_blocks == 51
    assert rate.delta.statement_calls == 1
    assert rate.delta.server_exec_ms == 2.0
    with pytest.raises(MetricsError):
        postgres_rate(after, before)
    with pytest.raises(MetricsError, match="事件"):
        postgres_rate(before, replace(after, event_rows=199))


@pytest.mark.unit
def test_postgres_window_refuses_changed_target_resets_and_negative_deltas() -> None:
    before = _edge()
    after = _closing_edge(before)
    assert after.statements is not None
    invalid = (
        replace(after, target_oid=43),
        replace(after, server_started_us=101),
        replace(after, stats_reset_us=99),
        replace(after, statements=None),
        replace(after, statements=replace(after.statements, stats_reset_us=101)),
        replace(after, statements=replace(after.statements, dealloc=1)),
        replace(after, statements=replace(after.statements, calls=9)),
        replace(after, statements=replace(after.statements, total_exec_ms=3.9)),
        replace(after, counters=replace(after.counters, blks_read=49)),
        replace(after, counters=replace(after.counters, blks_hit=99)),
        replace(after, counters=replace(after.counters, xact_rollback=0)),
        replace(after, counters=replace(after.counters, wal_instance_bytes=4095)),
        replace(after, flushed_at=10.3),
        replace(after, observed_at=float("nan")),
    )
    for edge in invalid:
        with pytest.raises(PgSampleError):
            PgWindow(before, 10.1, 10.4, edge).delta()
    for start, end in ((9.9, 10.1), (10.1, 10.6), (10.2, 10.2)):
        with pytest.raises(PgSampleError, match="业务窗"):
            PgWindow(before, start, end, after).delta()


@pytest.mark.unit
def test_postgres_no_extension_never_invents_server_timing() -> None:
    before = replace(_edge(), statements=None)
    after = replace(_closing_edge(before), statements=None)
    delta = PgWindow(before, 10.1, 10.4, after).delta()
    assert delta.statement_calls is None and delta.server_exec_ms is None
    assert "全进程" in delta.statement_source and "客户端耗时" in delta.statement_source


@pytest.mark.unit
def test_calibrated_pg_cost_uses_database_once_and_requires_independent_evidence() -> None:
    before = _edge()
    after = _closing_edge(before)
    window = PgWindow(before, 10.0, 10.5, after)
    delta = window.calibrated_delta(expected_calls=1, explained_block_gap=0)
    assert delta.counters.logical_blocks == delta.statement_blocks == 51
    assert (delta.statement_plans, delta.server_plan_ms, delta.server_exec_ms) == (1, .25, 2)
    assert (delta.statement_temp_read, delta.statement_temp_written, delta.statement_wal_bytes) == (2, 3, 50)
    extra = replace(after, counters=replace(after.counters, blks_hit=153))
    measured = replace(window, after=extra).calibrated_delta(expected_calls=1, explained_block_gap=3)
    assert measured.counters.logical_blocks == 54 and measured.statement_blocks == 51
    assert after.statements and before.statements
    for invalid in (
        replace(window, after=extra),
        replace(window, before=replace(before, flushed_connections=None)),
        replace(window, after=replace(after, flushed_connections=2)),
        replace(window, before=replace(before, statements=None), after=replace(after, statements=None)),
        replace(window, after=replace(after, statements=replace(after.statements, shared_blks_hit=99))),
        replace(
            window, after=replace(after, statements=replace(after.statements, total_plan_ms=float("nan"))),
        ),
        replace(window, after=replace(after, statements=replace(after.statements, wal_bytes=99))),
        replace(
            window, before=replace(before, statements=replace(before.statements, tracking_plans=False)),
            after=replace(after, statements=replace(after.statements, tracking_plans=False)),
        ),
    ):
        with pytest.raises(PgSampleError):
            invalid.calibrated_delta(expected_calls=1, explained_block_gap=0)
    with pytest.raises(PgSampleError, match="实发"):
        window.calibrated_delta(expected_calls=2, explained_block_gap=0)


@pytest.mark.integration
async def test_closed_pool_edges_reject_untracked_clients_and_keep_failed_round(
    isolated_datastore: dict[str, str],
) -> None:
    dsn = isolated_datastore["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    metrics = PostgresMetrics(dsn, tenant_id="sql-calibration")
    async with metrics.measure(business_connections=()) as quiet:
        assert (await metrics.sample(quiet.monitor)).connections_total == 0
    window = quiet.window()
    assert window.before.flushed_connections == window.after.flushed_connections == 0
    assert window.delta().counters.logical_blocks == 0
    async with pg_monitor(dsn) as mon, pg_connection(dsn) as owner:
        with pytest.raises(PgSampleError, match="未覆盖"):
            await mon.edge(business_connections=())
        with pytest.raises(PgSampleError, match="重复"):
            await mon.edge(business_connections=[owner, owner])
        async with owner.transaction():
            with pytest.raises(PgSampleError, match="空闲"):
                await mon.edge(business_connections=[owner])
        with pytest.raises(PgSampleError, match="未覆盖"):
            async with metrics.measure(business_connections=()):
                pytest.fail("未登记的业务连接不能开窗")
        assert metrics.failed_windows[-1].reason == "目标库有未覆盖的业务连接或后台进程"


@pytest.mark.integration
async def test_after_per_backend_flush_each_database_accounts_only_its_own_work(
    isolated_datastore: dict[str, str], datastore_template: dict[str, str],
) -> None:
    dsn = isolated_datastore["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    admin = await asyncio.to_thread(clone_datastore, datastore_template)
    try:
        setup = await asyncpg.connect(dsn, database=admin["name"])
        try:
            available = "pg_stat_statements" in await setup.fetchval("SHOW shared_preload_libraries")
            if available:
                await setup.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        finally:
            await setup.close()
        async with (
            pg_monitor(dsn, admin["name"]) as mon,
            pg_connection(dsn) as first,
            pg_connection(dsn) as second,
        ):
            clients = [first, second]
            sql = "SELECT count(*) FROM pg_catalog.pg_class"
            for client in [mon.connection, *clients]:
                if available:
                    await client.execute("SET pg_stat_statements.track_planning = on")
                assert await client.fetchval(sql) > 0
            before = await mon.edge(business_connections=clients)
            for workers, calls in ((clients, 4), ([mon.connection], 2)):
                start = monotonic()
                for worker in workers:
                    assert await worker.fetchval(sql) > 0
                end = monotonic()
                after = await mon.edge(business_connections=clients)
                window = PgWindow(before, start, end, after)
                if available:
                    delta = window.calibrated_delta(expected_calls=calls, explained_block_gap=0)
                    assert (delta.counters.logical_blocks > 0) == (workers is clients)
                else:
                    with pytest.raises(PgSampleError, match="缺少顶层语句"):
                        window.calibrated_delta(expected_calls=calls, explained_block_gap=0)
                before = after
    finally:
        await asyncio.to_thread(
            drop_datastore, admin["name"], admin["admin_database_url"], admin["redis_url"],
        )


@pytest.mark.unit
def test_postgres_state_breakdown_is_explicit_and_total_consistent() -> None:
    snapshot = _snapshot()
    assert snapshot.connections_idle_in_transaction == 2
    assert snapshot.connections_waiting == 0
    assert snapshot.idle_connections_outside_transaction == 30
    assert snapshot.state_buckets_total <= snapshot.connections_total


@pytest.mark.unit
def test_loop_costs_use_totals_and_reject_ambiguous_or_missing_outcomes() -> None:
    from tests.capacity.loop_comparison import Observation, evaluate_round, summarize

    window = PgWindow(_edge(), 10, 10.5, _closing_edge(_edge()))
    row = Observation("tenant", "run", "COMPLETED", "COMPLETED", 1, True, 8)
    one = evaluate_round(window, [row], 1, "stable")
    bigger = [replace(row, ref=str(i), latency_ms=10) for i in range(4)]
    two = evaluate_round(replace(window, finished_at=10.25), bigger, 4, "stable")
    total = summarize([one, two])
    assert total.rate == pytest.approx(5 / .75)
    assert total.blocks == 102 / 5
    assert total.p95 == 10 and total.success_rate == 1
    assert evaluate_round(window, [row, row], 2, "stable").succeeded == 0
    assert evaluate_round(window, [row, replace(row, tenant="other")], 2, "stable").succeeded == 2
    for invalid in (replace(row, persisted="FAILED"), replace(row, visible="CANCELLED"),
                    replace(row, terminals=2), replace(row, failure="TIMEOUT"),
                    replace(row, failure="SKIPPED"), replace(row, matched=False)):
        bad = evaluate_round(window, [invalid], 1, "stable")
        with pytest.raises(ValueError):
            summarize([bad])
    for missing in (replace(row, latency_ms=None), replace(row, latency_ms=-1),
                    replace(row, backpressure=True)):
        with pytest.raises(ValueError):
            evaluate_round(window, [missing], 1, "stable")
    with pytest.raises(ValueError):
        evaluate_round(window, [row], 2, "stable")
    with pytest.raises(ValueError):
        evaluate_round(window, [row], 1, "")


@pytest.mark.unit
def test_paired_resampling_rejects_order_bias_and_average_throughput_trap() -> None:
    from tests.capacity.loop_comparison import Round, paired_gain, summarize

    base = Round(2, 2, 20, (8, 8))
    fast = Round(2, .1, 10, (5, 5))
    slow = Round(2, 5, 12, (5, 5))
    assert summarize([fast, slow]).rate < summarize([base, base]).rate
    assert not paired_gain([(base, fast, True), (base, slow, False)]).stable
    assert paired_gain([(base, fast, True), (base, fast, False)]).stable
    with pytest.raises(ValueError):
        paired_gain([(base, fast, True)])
    with pytest.raises(ValueError):
        paired_gain([(base, fast, True), (base, replace(fast, planned=3), False)])
    with pytest.raises(ValueError):
        summarize([replace(base, seconds=0)])


@pytest.mark.unit
def test_execution_gain_refuses_a_faster_local_path_with_a_costlier_database_or_tail() -> None:
    from tests.capacity.loop_comparison import Round, paired_gain

    before = Round(20, 2, 100, (2,) * 20)
    for after in (
        Round(20, 1, 101, (1,) * 20),
        Round(20, 1, 90, (1,) * 18 + (3, 4)),
        Round(20, 2.1, 90, (1,) * 20),
    ):
        assert not paired_gain([(before, after, True), (before, after, False)]).stable


@pytest.mark.unit
def test_campaign_rejects_missing_stale_or_reused_build_evidence() -> None:
    from tests.capacity.loop_comparison import verify_build_pairs

    frozen = ("a", "b", "c")
    ab, bc, ac = ("a", "b", "b", "a"), ("b", "c", "c", "b"), ("a", "c", "c", "a")
    verify_build_pairs(frozen, (ab, bc, ac))
    for comparisons in (
        (ab, bc), (ab, bc, ab), (ab, bc, ac[:-1]), (ab, bc, ("c", "a", "c", "a")),
        (("a", "b-old", "b-old", "a"), bc, ac),
    ):
        with pytest.raises(ValueError):
            verify_build_pairs(frozen, comparisons)
    with pytest.raises(ValueError):
        verify_build_pairs(("a", "a", "c"), (("a",) * 4, ac, ac))


@pytest.mark.unit
def test_entry_coverage_needs_every_stop_receipt_and_refresh_exactly_once() -> None:
    from tests.capacity.loop_comparison import verify_operations

    planned = ("stop1", "stop2", "part1", "part2", "read", "refresh")
    verify_operations(planned, tuple(reversed(planned)))
    for observed in (planned[1:], planned[:-1], (*planned, "part1"), ("stop2", *planned[1:])):
        with pytest.raises(ValueError):
            verify_operations(planned, observed)
    with pytest.raises(ValueError):
        verify_operations(("id", "id"), ("id", "id"))
    with pytest.raises(ValueError):
        verify_operations((), ())


@pytest.mark.unit
def test_entry_regressions_compare_each_size_and_both_orders_separately() -> None:
    from tests.capacity.loop_comparison import Round, entry_regressions

    old = Round(100, 2, 800, (2,) * 100)
    better = Round(100, 1, 500, (1,) * 100)
    assert not entry_regressions([(old, better, True), (old, better, False)])
    slower = replace(better, samples=(1,) * 98 + (3, 3))
    assert "p99" in entry_regressions([(old, better, True), (old, slower, False)])
    costlier = replace(better, logical_blocks=801)
    assert "blocks" in entry_regressions([(old, costlier, True), (old, better, False)])
    for sample in (float("nan"), -1, float("inf")):
        invalid = replace(better, samples=(sample,) * 100)
        with pytest.raises(ValueError):
            entry_regressions([(old, invalid, True), (old, better, False)])
    with pytest.raises(ValueError):
        entry_regressions([(old, better, True)])
    with pytest.raises(ValueError):
        entry_regressions([(old, better, True), (old, replace(better, samples=(1,)), False)])
