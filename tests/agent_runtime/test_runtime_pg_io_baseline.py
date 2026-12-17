from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REQUIREMENT_DIR = REPO_ROOT / ".code-flow/tasks/2026-12-16/runtime-pg-io-reduction"
BASELINE_SCRIPT = REQUIREMENT_DIR / "baseline/run_profile_baseline.py"
VERIFIER_SCRIPT = REPO_ROOT / "scripts/verify_runtime_pg_io_perf_gate.py"
OLD_BASELINE = REQUIREMENT_DIR / "baseline/current-baseline.json"
PG_PROBE = REPO_ROOT / "scripts/probe_runtime_pg.py"
REDIS_PROBE = REPO_ROOT / "scripts/probe_runtime_redis_control.py"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def baseline_mod() -> Any:
    return _load_module("runtime_pg_io_baseline_under_test", BASELINE_SCRIPT)


@pytest.fixture(scope="module")
def verifier_mod() -> Any:
    return _load_module("runtime_pg_io_verifier_under_test", VERIFIER_SCRIPT)


def test_verifier_capacity_compare_rejects_first_delta_regression(
    verifier_mod: Any,
) -> None:
    policy = {
        "latency_tolerance_fraction": 0.1,
        "throughput_tolerance_fraction": 0.0,
        "min_io_reduction_fraction": 0.05,
    }
    baseline = {
        "users": 400,
        "completed": 400,
        "system_error_ratio": 0.0,
        "wall_seconds": 32.0,
        "admission_p95_ms": 100.0,
        "first_delta_p95_ms": 1000.0,
    }
    candidate = {**baseline, "first_delta_p95_ms": 5000.0}
    errors = verifier_mod._capacity_compare_errors(
        label="scenario[capacity_400_600_800].400",
        baseline=baseline,
        candidate=candidate,
        policy=policy,
    )
    assert any("first_delta_p95_ms" in item for item in errors)


def test_verifier_capacity_compare_enforces_profiles_exit_and_background_metrics(
    verifier_mod: Any, tmp_path: Path
) -> None:
    errors = verifier_mod._capacity_raw_profiles_errors(
        {},
        prefix="scenario[capacity_400_600_800]",
        manifest_dir=tmp_path,
        current_source={"digest": "candidate", "revision": "a"},
        manifest_environment={},
        baseline=False,
    )
    assert any("raw_artifacts must map exactly 400/600/800" in item for item in errors)
    missing_raw = {
        "scenario": "capacity_400_600_800",
        "scenario_mode": "normal",
        "source": {"digest": "candidate", "revision": "a"},
        "environment": {},
        "summary": {
            "status": "passed",
            "profiles": {"400": {}, "600": {}, "800": {}},
        },
        "raw_artifacts": {
            "400": {"path": "missing-400.json", "sha256": "0" * 64, "bytes": 1},
            "600": [
                {
                    "path": f"missing-600-{index}.json",
                    "sha256": f"{index + 1:064x}",
                    "bytes": 1,
                }
                for index in range(3)
            ],
            "800": {"path": "missing-800.json", "sha256": "0" * 64, "bytes": 1},
        },
    }
    missing_errors = verifier_mod._capacity_raw_profiles_errors(
        missing_raw,
        prefix="scenario[capacity_400_600_800]",
        manifest_dir=tmp_path,
        current_source={"digest": "candidate", "revision": "a"},
        manifest_environment={},
        baseline=False,
    )
    assert any("raw[600][0]" in item and "missing artifact" in item for item in missing_errors)
    assert any("raw[800][0]" in item and "missing artifact" in item for item in missing_errors)
    policy = {"latency_tolerance_fraction": 0.1}
    full = {
        "latency_tolerance_fraction": 0.1,
        "throughput_tolerance_fraction": 0.0,
        "min_io_reduction_fraction": 0.05,
    }
    baseline = {
        "users": 400,
        "completed": 400,
        "system_error_ratio": 0.0,
        "wall_seconds": 32.0,
        "admission_p95_ms": 100.0,
        "first_delta_p95_ms": 1000.0,
        "pytest_exitstatus": 0,
        "events_batched": 1000.0,
        "background_sql_statements": 1000.0,
        "background_sql_by_stage": {"bg:delivery": 200.0, "bg:tail": 500.0, "bg:unlabeled": 300.0},
        "maintenance_ok_total": 100.0,
        "runtime_cpu_pct": 20.0,
        "event_tail_wakeups": 400.0,
        "wakeup_hint_events": {},
    }
    candidate = {
        **baseline,
        "pytest_exitstatus": 1,
        "background_sql_by_stage": {"bg:delivery": 200.0, "bg:tail": 500.0, "bg:unlabeled": 900.0},
        "runtime_cpu_pct": 40.0,
        "wakeup_hint_events": {},
    }
    errors = verifier_mod._capacity_compare_errors(
        label="scenario[capacity_400_600_800].400",
        baseline=baseline,
        candidate=candidate,
        policy=full,
    )
    assert any("pytest_exitstatus" in item for item in errors)
    assert any("bg:unlabeled_per_event" in item for item in errors)
    assert any("runtime_cpu_pct" in item for item in errors)
    assert any("wakeup_hint_events" in item for item in errors)
    roles = verifier_mod._scenario_compare_errors(
        scenario="capacity_400_600_800",
        baseline_summary={"profiles": {"400": baseline, "600": baseline}},
        candidate_summary={"profiles": {"400": baseline, "600": baseline}},
        policy=policy,
    )
    assert any("profile set must be exactly 400/600/800" in item for item in roles)


def test_verifier_capacity_compare_rejects_duplicate_600_repeat_artifacts(
    verifier_mod: Any, tmp_path: Path
) -> None:
    duplicate_sha = "a" * 64
    document = {
        "scenario": "capacity_400_600_800",
        "scenario_mode": "normal",
        "source": {"digest": "candidate", "revision": "a"},
        "environment": {},
        "summary": {
            "status": "passed",
            "profiles": {"400": {}, "600": {}, "800": {}},
        },
        "raw_artifacts": {
            "400": {"path": "missing-400.json", "sha256": "b" * 64, "bytes": 1},
            "600": [
                {
                    "path": f"missing-600-{index}.json",
                    "sha256": duplicate_sha,
                    "bytes": 1,
                }
                for index in range(3)
            ],
            "800": {"path": "missing-800.json", "sha256": "c" * 64, "bytes": 1},
        },
    }
    errors = verifier_mod._capacity_raw_profiles_errors(
        document,
        prefix="scenario[capacity_400_600_800]",
        manifest_dir=tmp_path,
        current_source={"digest": "candidate", "revision": "a"},
        manifest_environment={},
        baseline=False,
    )
    assert any("duplicate capacity repeat artifacts" in item for item in errors)


def test_verifier_capacity_compare_rejects_per_success_background_growth(
    verifier_mod: Any,
) -> None:
    policy = {
        "latency_tolerance_fraction": 0.1,
        "throughput_tolerance_fraction": 0.0,
        "min_io_reduction_fraction": 0.05,
    }
    baseline = {
        "users": 400,
        "completed": 400,
        "system_error_ratio": 0.0,
        "wall_seconds": 32.0,
        "admission_p95_ms": 100.0,
        "first_delta_p95_ms": 1000.0,
        "pytest_exitstatus": 0,
        "events_batched": 1000.0,
        "background_sql_statements": 8000.0,
        "background_sql_by_stage": {"bg:tail": 4000.0, "bg:unlabeled": 4000.0},
        "background_sql_per_success": 20.0,
        "background_sql_per_event": 8.0,
        "maintenance_ok_total": 100.0,
        "event_tail_wakeups": 500.0,
        "wakeup_hint_events": {"memory:timeout": 1.0},
    }
    candidate = {
        **baseline,
        "events_batched": 1400.0,
        "background_sql_statements": 9000.0,
        "background_sql_per_success": 22.5,
        "background_sql_per_event": 6.43,
        "background_sql_by_stage": {"bg:tail": 4500.0, "bg:unlabeled": 4500.0},
    }
    errors = verifier_mod._capacity_compare_errors(
        label="scenario[capacity_400_600_800].400",
        baseline=baseline,
        candidate=candidate,
        policy=policy,
    )
    assert any("background_sql_per_success" in item for item in errors)


def test_verifier_required_min_io_reduction_is_not_allowance(
    verifier_mod: Any,
) -> None:
    errors: list[str] = []
    verifier_mod._compare_required_reduction(
        errors,
        label="logical_io_bytes",
        baseline=100.0,
        candidate=96.0,
        min_reduction=0.05,
    )
    assert errors
    passed: list[str] = []
    verifier_mod._compare_required_reduction(
        passed,
        label="logical_io_bytes",
        baseline=100.0,
        candidate=95.0,
        min_reduction=0.05,
    )
    assert passed == []


def test_verifier_1000_raw_exitstatus_conflict_fails(
    verifier_mod: Any, tmp_path: Path
) -> None:
    import hashlib

    raw = {
        "users": 1000,
        "admitted": 1000,
        "completed": 1000,
        "system_error_ratio": 0.0,
        "wall_seconds": 10.0,
        "admission_ms": {"p95": 10.0},
        "first_delta_ms": {"p95": 100.0},
        "postgres": {"wal_bytes_per_sec": 10.0, "commits_per_sec": 1.0},
        "unit_metrics": {"agent-runtime": {"event_batch_events_total": 10.0}},
        "source": {"digest": "candidate", "revision": "a"},
        "environment": {},
        "pytest_exitstatus": 1,
    }
    raw_path = tmp_path / "raw.json"
    raw_bytes = json.dumps(raw).encode()
    raw_path.write_bytes(raw_bytes)
    cpu_path = tmp_path / "cpu.txt"
    cpu_path.write_text(
        "1 runtime 10.0% 5.0% 5.0% 1\n", encoding="utf-8"
    )
    cpu_bytes = cpu_path.read_bytes()
    document = {
        "scenario": "capacity_1000x1",
        "scenario_mode": "normal",
        "source": {"digest": "candidate", "revision": "a"},
        "environment": {},
        "summary": verifier_mod._capacity_raw_computed(raw),
        "raw_artifact": {
            "path": "raw.json",
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "bytes": len(raw_bytes),
        },
        "cpu_artifact": {
            "path": "cpu.txt",
            "sha256": hashlib.sha256(cpu_bytes).hexdigest(),
            "bytes": len(cpu_bytes),
        },
    }
    errors = verifier_mod._capacity_1000_artifact_errors(
        document,
        prefix="scenario[capacity_1000x1]",
        manifest_dir=tmp_path,
        current_source={"digest": "candidate", "revision": "a"},
        manifest_environment={},
        baseline=False,
    )
    assert any("pytest_exitstatus must be 0" in item for item in errors)


def test_verifier_compare_rejects_reduced_egress_and_idle_evidence_query(
    verifier_mod: Any,
) -> None:
    policy = {"latency_tolerance_fraction": 0.1}
    egress_errors = verifier_mod._scenario_compare_errors(
        scenario="egress_artifact_registration",
        baseline_summary={
            "logical_io_bytes": 100.0,
            "sql_calls": 10.0,
            "transactions": 5.0,
            "wall_sec": 2.0,
            "egress_calls": 8,
            "artifact_registrations": 5,
        },
        candidate_summary={
            "logical_io_bytes": 90.0,
            "sql_calls": 9.0,
            "transactions": 4.0,
            "wall_sec": 1.5,
            "egress_calls": 7,
            "artifact_registrations": 5,
        },
        policy=policy,
    )
    assert any("egress_calls reduced" in item for item in egress_errors)
    idle_errors = verifier_mod._scenario_compare_errors(
        scenario="idle_multi_replica",
        baseline_summary={"runtime_replicas": 2, "idle_pg_queries": 100, "idle_commits": 5},
        candidate_summary={
            "runtime_replicas": 2,
            "idle_pg_queries": 90,
            "idle_commits": 4,
            "evidence_queries": 3,
        },
        policy=policy,
    )
    assert any("idle evidence queries must be 0" in item for item in idle_errors)


def test_verifier_baseline_source_rejects_current_candidate_digest(
    verifier_mod: Any,
) -> None:
    current = {"digest": "candidate-digest", "revision": "abc"}
    errors = verifier_mod._baseline_source_binding_errors(
        {"source": current}, label="baseline", current_source=current
    )
    assert any("current candidate source digest" in item for item in errors)


@pytest.fixture(scope="module")
def pg_probe_mod() -> Any:
    return _load_module("runtime_pg_probe_under_test", PG_PROBE)


@pytest.fixture(scope="module")
def redis_probe_mod() -> Any:
    return _load_module("runtime_redis_probe_under_test", REDIS_PROBE)


def _artifact(
    *,
    wall_sec: float = 10.0,
    status: str = "COMPLETED",
    error_code: str | None = None,
    logical_io_bytes: float = 1_000_000.0,
    sql_calls: float = 500.0,
    transactions: float = 200.0,
    buffer_io_bytes: float = 800_000.0,
    wal_bytes: float = 150_000.0,
    temp_bytes: float = 50_000.0,
    events_total: int = 100,
    audits: dict[str, int] | None = None,
    probes: dict[str, int] | None = None,
    scenario: str = "single_run_195_193",
    mode: str = "normal",
    environment: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    audits = audits or {"model_invocation_audit": 10, "tool_call_audit": 10}
    probes = probes or {"main_calls": 10, "tool_calls_returned": 9, "summary_calls": 1}
    return {
        "schema_version": 2,
        "scenario": scenario,
        "scenario_mode": mode,
        "captured_at": "2026-12-16T00:00:00+00:00",
        "environment": environment
        or {
            "pg_version": "15.18",
            "pg_block_size": 8192,
            "redis_version": "6.2.20",
            "redis_role": "master",
        },
        "profile": profile
        or {
            "tool_calls_planned": 9,
            "model_calls_planned": 10,
            "tool_mix": {"execute": 9},
            "notes": "synthetic",
        },
        "run": {
            "run_id": "run-synthetic",
            "status": status,
            "error_code": error_code,
            "wall_sec": wall_sec,
            "events_total": events_total,
            "events_by_type": {"RUN_COMPLETED": 1},
            "audits": audits,
            "probe_stats": probes,
        },
        "idle_window": {"sec": 1.0, "xact_commit": 0},
        "run_window": {
            "xact_commit_net": transactions,
            "xact_rollback_net": 0.0,
            "statement_calls_net": sql_calls,
            "statement_wal_bytes_net": wal_bytes,
            "counter_deltas_net": {
                "blks_hit": buffer_io_bytes / 8192,
                "blks_read": 0.0,
                "temp_bytes": temp_bytes,
            },
            "instance_counters_net": {"wal.wal_bytes": wal_bytes},
        },
        "stage_breakdown": {"event": {"statements": 5.0, "transactions": 2.0}},
        "io_summary": {
            "logical": {
                "logical_io_bytes": logical_io_bytes,
                "components": {
                    "sql_calls": sql_calls,
                    "transactions": transactions,
                    "buffer_io_bytes": buffer_io_bytes,
                    "wal_bytes": wal_bytes,
                    "temp_bytes": temp_bytes,
                },
            },
            "physical": {"status": "partial", "entries": {}, "missing_reasons": {"host": "test"}},
        },
        "evidence_metrics": {"status": "not_applicable", "reason": "pre-change schema"},
        "disk_io": {"host_iostat": {}, "containers": {}},
        "redis": {
            "idle": {},
            "run": {
                "total_commands_processed_net": 10.0,
                "commands_net": {"eval": {"calls": 1.0, "usec": 100.0}},
                "cpu_total_ms_net": 0.5,
                "used_memory_end": 1000.0,
            },
            "config": {},
            "latency_after_usec": {},
            "control": {"status": "not_collected", "reason": "synthetic test"},
        },
        "runtime_metrics_deltas": {},
        "unit_metrics_deltas": {},
        "db_metrics_by_unit": {},
        "cleanup": {"datastore": "test", "root": "/tmp/test"},
    }


def _pair(
    baseline_mod: Any,
    *,
    baseline_overrides: list[dict[str, Any]] | None = None,
    candidate_overrides: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    base_specs = baseline_overrides or [{}, {}]
    cand_specs = candidate_overrides or [
        {"logical_io_bytes": 650_000.0, "sql_calls": 300.0, "transactions": 120.0},
        {"logical_io_bytes": 660_000.0, "sql_calls": 310.0, "transactions": 125.0},
    ]
    return (
        [_artifact(**spec) for spec in base_specs],
        [_artifact(**spec) for spec in cand_specs],
    )


def test_valid_document_passes_validation(baseline_mod: Any) -> None:
    baseline_mod.validate_baseline_document(_artifact())


@pytest.mark.parametrize(
    "field",
    ["schema_version", "environment", "stage_breakdown", "io_summary", "evidence_metrics"],
)
def test_old_raw_baseline_missing_new_schema_is_explicit(baseline_mod: Any, field: str) -> None:
    errors = baseline_mod.baseline_document_errors(json.loads(OLD_BASELINE.read_text(encoding="utf-8")))
    assert errors
    assert any(field in error for error in errors)


def test_missing_evidence_or_redis_control_marker_rejected(baseline_mod: Any) -> None:
    document = _artifact()
    document["evidence_metrics"] = {"status": "available"}
    document["redis"]["control"] = {"status": "not_collected"}
    errors = baseline_mod.baseline_document_errors(document)
    assert any("evidence_metrics" in error for error in errors)
    assert any("redis.control" in error for error in errors)


def test_stage_breakdown_groups_metrics_by_stage(baseline_mod: Any) -> None:
    result = baseline_mod.stage_breakdown(
        {
            'db_statements_total{service="agent-runtime",stage="model"}': 10.0,
            'db_statements_total{service="agent-runtime",stage="event"}': 4.0,
            'db_transactions_total{service="agent-runtime",stage="model"}': 3.0,
            'db_transactions_total{stage="event"}': 2.0,
            "other_metric": 99.0,
        }
    )
    assert result == {
        "event": {"statements": 4.0, "transactions": 2.0},
        "model": {"statements": 10.0, "transactions": 3.0},
    }


def test_logical_io_summary_computes_bytes_and_components(baseline_mod: Any) -> None:
    result = baseline_mod.logical_io_summary(
        {
            "statement_calls_net": 12.0,
            "xact_commit_net": 4.0,
            "xact_rollback_net": 3.0,
            "statement_wal_bytes_net": 100.0,
            "counter_deltas_net": {"blks_hit": 10.0, "blks_read": 2.0, "temp_bytes": 50.0},
            "instance_counters_net": {"wal.wal_bytes": 300.0},
        },
        block_size=8192,
    )
    assert result["components"] == {
        "sql_calls": 12.0,
        "transactions": 7.0,
        "buffer_io_bytes": 98304.0,
        "wal_bytes": 300.0,
        "temp_bytes": 50.0,
    }
    assert result["logical_io_bytes"] == 98654.0


def test_physical_io_summary_exposes_missing_sources(baseline_mod: Any) -> None:
    result = baseline_mod.physical_io_summary(
        {"error": "iostat missing"}, {"rbytes": 1}, {"wbytes": 2}
    )
    assert result["status"] == "partial"
    assert "host_iostat" in result["missing_reasons"]


def test_redis_control_metrics_marks_uncollected_and_summarizes(baseline_mod: Any) -> None:
    snapshot = {"fields": {"used_memory": 10, "used_memory_peak": 20, "maxmemory": 30}}
    missing = baseline_mod.redis_control_metrics(snapshot)
    assert missing["status"] == "not_collected"
    assert missing["reason"]
    assert missing["steady_memory"]["used_memory"] == 10
    available = baseline_mod.redis_control_metrics(
        snapshot,
        latency_us_by_master={
            "m1": [100, 200, 300, 400],
            "m2": [50, 60, 70, 80],
        },
        tenant_hot_master="m1",
    )
    assert available["status"] == "available"
    assert available["hottest_master"] == "m1"
    assert available["per_master"]["m1"]["p99_us"] == 400.0
    assert available["combined"]["count"] == 8


def test_redis_control_metrics_rejects_unknown_hot_master(baseline_mod: Any) -> None:
    with pytest.raises(ValueError, match="tenant_hot_master"):
        baseline_mod.redis_control_metrics(
            {"fields": {}},
            latency_us_by_master={"m1": [1.0]},
            tenant_hot_master="m9",
        )


def test_compare_passes_for_synthetic_optimized_pair(baseline_mod: Any) -> None:
    base, cand = _pair(baseline_mod)
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is True, report
    assert report["repeats"] == {"baseline": 2, "candidate": 2}
    assert report["components"]["logical_io_bytes"]["change_pct"] < 0


def test_compare_rejects_insufficient_repeats(baseline_mod: Any) -> None:
    base, cand = _pair(baseline_mod, baseline_overrides=[{}])
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("insufficient repeats" in item for item in report["failures"])


def test_compare_rejects_missing_required_metric(baseline_mod: Any) -> None:
    base, cand = _pair(baseline_mod)
    del cand[0]["run_window"]["statement_calls_net"]
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("statement_calls_net" in item for item in report["failures"])


def test_compare_rejects_insufficient_io_drop(baseline_mod: Any) -> None:
    base, cand = _pair(
        baseline_mod,
        candidate_overrides=[
            {"logical_io_bytes": 980_000.0},
            {"logical_io_bytes": 975_000.0},
        ],
    )
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("PG logical IO" in item for item in report["failures"])


def test_compare_rejects_repeated_latency_and_throughput_regression(baseline_mod: Any) -> None:
    base, cand = _pair(
        baseline_mod,
        candidate_overrides=[
            {"wall_sec": 12.0},
            {"wall_sec": 12.5},
        ],
    )
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("latency" in item for item in report["failures"])
    assert any("throughput" in item for item in report["failures"])


def test_compare_rejects_single_dominant_latency_regression(baseline_mod: Any) -> None:
    base, cand = _pair(
        baseline_mod,
        candidate_overrides=[{"wall_sec": 10.0}, {"wall_sec": 30.0}],
    )
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("latency" in item for item in report["failures"])


def test_compare_rejects_cheating_and_failure_status(baseline_mod: Any) -> None:
    base, cand = _pair(
        baseline_mod,
        candidate_overrides=[
            {"events_total": 50},
            {"events_total": 50},
        ],
    )
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("cheating" in item for item in report["failures"])
    base2, cand2 = _pair(
        baseline_mod,
        candidate_overrides=[
            {"status": "FAILED", "error_code": "RUN_ABANDONED"},
            {"status": "FAILED", "error_code": "RUN_ABANDONED"},
        ],
    )
    report2 = baseline_mod.compare_run_artifacts(base2, cand2)
    assert report2["passed"] is False
    assert any("not a successful run" in item for item in report2["failures"])


def test_compare_rejects_identity_profile_environment_and_mode_mismatch(baseline_mod: Any) -> None:
    base, cand = _pair(baseline_mod)
    cand[0]["environment"] = {
        "pg_version": "15.5",
        "pg_block_size": 8192,
        "redis_version": "6.2.20",
        "redis_role": "master",
    }
    report = baseline_mod.compare_run_artifacts(base, cand)
    assert report["passed"] is False
    assert any("environment" in item for item in report["failures"])
    base2, cand2 = _pair(baseline_mod)
    cand2[0]["profile"] = {
        "tool_calls_planned": 1,
        "model_calls_planned": 1,
        "tool_mix": {"execute": 1},
        "notes": "synthetic",
    }
    report2 = baseline_mod.compare_run_artifacts(base2, cand2)
    assert report2["passed"] is False
    assert any("profile" in item for item in report2["failures"])
    base3, cand3 = _pair(baseline_mod)
    base3[0]["scenario_mode"] = "fault"
    base3[1]["scenario_mode"] = "fault"
    report3 = baseline_mod.compare_run_artifacts(base3, cand3)
    assert report3["passed"] is False
    assert any("scenario_mode" in item for item in report3["failures"])


def test_compare_marks_near_zero_noise_without_suppressing_gate(baseline_mod: Any) -> None:
    base, cand = _pair(baseline_mod)
    report = baseline_mod.compare_run_artifacts(
        base,
        cand,
        policy={"near_zero_floor": 2_000_000.0},
    )
    assert report["passed"] is True
    assert "logical_io_bytes" in report["near_zero_metrics"]
    assert any("near_zero" in item for item in report["warnings"])


def test_existing_baseline_file_is_not_overwritten_without_flag(baseline_mod: Any, tmp_path: Path) -> None:
    output = tmp_path / "raw-baseline.json"
    output.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError, match="拒绝覆盖原始样本"):
        baseline_mod.ensure_output_writable(output, allow_overwrite=False)
    baseline_mod.ensure_output_writable(output, allow_overwrite=True)


def test_pg_probe_is_read_only_and_masks_password(pg_probe_mod: Any) -> None:
    source = PG_PROBE.read_text(encoding="utf-8")
    assert '"default_transaction_read_only": "on"' in source
    assert '"statement_timeout": "5000"' in source
    assert pg_probe_mod._norm_url("postgresql+asyncpg://u:p@host/db") == "postgresql://u:p@host/db"
    masked = pg_probe_mod._safe_error(RuntimeError("connection failed for p@ss"), "p@ss")
    assert "p@ss" not in masked
    assert "***" in masked


def test_redis_probe_parses_cluster_inputs_and_masks_password(redis_probe_mod: Any) -> None:
    parts, port, username, password, tls = redis_probe_mod._parse_url(
        "redis://user:s3cr3t@cache.local:6380/0"
    )
    assert (parts.hostname, port, username, password, tls) == (
        "cache.local",
        6380,
        "user",
        "s3cr3t",
        False,
    )
    assert redis_probe_mod._parse_seeds("[::1]:7001,host:7002") == [
        ("::1", 7001),
        ("host", 7002),
    ]
    masked = redis_probe_mod._safe_error(RuntimeError("auth s3cr3t failed"), "s3cr3t")
    assert "s3cr3t" not in masked
    assert "***" in masked
    source = REDIS_PROBE.read_text(encoding="utf-8")
    assert "密码/凭据不输出" in source
    assert "redis.replicate_commands" in source
