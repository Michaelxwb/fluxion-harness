from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE_PATH = REPO_ROOT / "scripts" / "verify_scheduled_task_hardening_gate.py"
BASELINE_PATH = REPO_ROOT / "scripts" / "verify_scheduled_task_hardening_baseline.py"
BASE_SOURCE = {"revision": "base-rev", "digest": "a" * 64, "git_dirty": False}
CAND_SOURCE = {"revision": "cand-rev", "digest": "b" * 64, "git_dirty": True}
BASE_ENV = {
    "pg_version": "15.18",
    "redis_version": "6.2.20",
    "redis_role": "master",
    "os": "test-os",
    "machine": "arm64",
    "cpu_count": 4,
    "python": "3.12",
    "source": BASE_SOURCE,
    "workspace": {"digest": "c" * 64, "git_dirty": False},
}
CAND_ENV = {
    **{k: v for k, v in BASE_ENV.items() if k not in {"source", "workspace"}},
    "source": CAND_SOURCE,
    "workspace": {"digest": "d" * 64, "git_dirty": True},
}
POLICY = {
    "min_repeats": 2,
    "normalization": "per_processed_occurrence",
    "io_tolerance_fraction": 0.0,
    "latency_tolerance_fraction": 0.1,
    "throughput_tolerance_fraction": 0.3,
    "shared_buffer_reads_absolute_tolerance": 0.25,
    "db_time_absolute_tolerance_ms": 0.35,
}
SCENARIO_IDS = ("single_low", "same_user_burst", "multi_user_burst", "skip_quota")
EXPLAIN_IDS = (
    "claim_query",
    "claim_query_null_revision",
    "last_fire_query",
    "quota_count_query",
    "draft_read_query",
)
GATE_IDS = (
    "normal_agentic_fire_io",
    "skip_zero_console_material",
    "claim_query_plan",
    "last_fire_query_plan",
    "same_moment_batch_latency",
    "maintenance_bounded_scans",
    "lease_fencing_recheck",
    "precheck_race_zero_write",
    "multi_slot_fire_execution_conflict",
    "enumeration_truncation",
    "draft_read_single_query",
)


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gate() -> Any:
    return _load(GATE_PATH, "scheduled_hardening_gate_test_module")


@pytest.fixture(scope="module")
def baseline_verifier() -> Any:
    return _load(BASELINE_PATH, "scheduled_hardening_baseline_test_module")


def _repeat(path_kind: str, *, io_scale: float = 1.0, console_calls: int = 5) -> dict[str, Any]:
    succeeded, skipped, executions = (5, 0, 5) if path_kind == "normal" else (0, 5, 0)
    metrics = {
        "sql_calls": 50 * io_scale,
        "transactions": 20 * io_scale,
        "pg_stat_statements_calls": 45,
        "shared_buffer_hits": 100 * io_scale,
        "shared_buffer_reads": 10 * io_scale,
        "wal_bytes": 500 * io_scale,
        "db_time_ms": 25.0 * io_scale,
        "console_material_calls": console_calls,
        "wall_seconds": 0.1,
        "throughput_occ_per_sec": 50.0,
        "p95_latency_ms": 5.0,
        "p99_latency_ms": 6.0,
    }
    denominator = succeeded if path_kind == "normal" else skipped
    normalized = {
        key: metrics[key] / max(1, denominator)
        for key in (
            "sql_calls",
            "transactions",
            "shared_buffer_reads",
            "shared_buffer_hits",
            "wal_bytes",
            "db_time_ms",
        )
    }
    return {
        "repeat": 1,
        "occurrences_succeeded": succeeded,
        "occurrences_skipped": skipped,
        "executions_created": executions,
        "metrics": metrics,
        "normalized": normalized,
        "collection_started_at": "2026-12-19T00:00:00+00:00",
        "collection_finished_at": "2026-12-19T00:00:01+00:00",
    }


def _scenario(
    scenario_id: str,
    path_kind: str,
    *,
    environment: dict[str, Any],
    source: dict[str, Any],
    io_scale: float = 1.0,
    console_calls: int | None = None,
) -> dict[str, Any]:
    calls = (
        console_calls
        if console_calls is not None
        else (0 if path_kind == "skip" else 5)
    )
    repeats = [
        _repeat(path_kind, io_scale=io_scale, console_calls=calls) | {"repeat": index + 1}
        for index in range(2)
    ]
    succeeded = sum(int(item["occurrences_succeeded"]) for item in repeats)
    skipped = sum(int(item["occurrences_skipped"]) for item in repeats)
    executions = sum(int(item["executions_created"]) for item in repeats)
    denominator = succeeded if path_kind == "normal" else skipped
    normalized = {
        key: sum(float(item["metrics"][key]) for item in repeats) / denominator
        for key in (
            "sql_calls",
            "transactions",
            "shared_buffer_reads",
            "shared_buffer_hits",
            "wal_bytes",
            "db_time_ms",
        )
    }
    return {
        "collection_origin": "real",
        "synthetic": False,
        "scenario_id": scenario_id,
        "path_kind": path_kind,
        "repeats": repeats,
        "aggregate": {
            "occurrences_succeeded": succeeded,
            "occurrences_skipped": skipped,
            "executions_created": executions,
            "normalized": normalized,
            "console_material_calls": sum(
                int(item["metrics"]["console_material_calls"]) for item in repeats
            ),
        },
        "environment": environment,
        "source": source,
    }


def _explain(
    explain_id: str,
    *,
    environment: dict[str, Any],
    source: dict[str, Any],
    plan: str,
    scan_rows: int,
) -> dict[str, Any]:
    return {
        "collection_origin": "real",
        "synthetic": False,
        "explain_id": explain_id,
        "explain_analyze_buffers": True,
        "sql": f"SELECT 1 /* {explain_id} */",
        "plan": plan,
        "execution_time_ms": 1.0,
        "planning_time_ms": 0.1,
        "scan_rows": scan_rows,
        "shared_buffer_hits": 2,
        "shared_buffer_reads": 0,
        "environment": environment,
        "source": source,
    }


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _artifact_entry(root: Path, relative: str) -> dict[str, Any]:
    path = root / relative
    data = path.read_bytes()
    return {
        "path": relative,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def _rewrite_artifact(root: Path, manifest_path: Path, relative: str, doc: dict[str, Any]) -> None:
    _write_json(root / relative, doc)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["artifacts"]:
        if entry["path"] == relative:
            entry.update(_artifact_entry(root, relative))
            break
    _write_json(manifest_path, manifest)


def _write_fixture(tmp_path: Path, *, overrides: dict[str, Any] | None = None) -> Path:
    root = tmp_path / "baseline"
    base_scenarios = {
        scenario_id: _scenario(
            scenario_id,
            "skip" if scenario_id == "skip_quota" else "normal",
            environment=BASE_ENV,
            source=BASE_SOURCE,
            console_calls=5 if scenario_id == "skip_quota" else 5,
        )
        for scenario_id in SCENARIO_IDS
    }
    for scenario_id, doc in base_scenarios.items():
        _write_json(root / "raw" / f"{scenario_id}.json", doc)
    base_explains: dict[str, dict[str, Any]] = {}
    for explain_id in EXPLAIN_IDS:
        plan = (
            "Execution Time: 1.0 ms Shared Hit Blocks: 2 Actual Rows: 1 "
            "Index Scan using ix_task_schedule_due"
        )
        base_explains[explain_id] = _explain(
            explain_id, environment=BASE_ENV, source=BASE_SOURCE, plan=plan, scan_rows=1
        )
        _write_json(root / "raw" / f"explain_{explain_id}.json", base_explains[explain_id])
    base_manifest = {
        "manifest_version": 1,
        "collection_origin": "real",
        "scenario": "scheduled-task-hardening-baseline",
        "scenario_mode": "baseline",
        "captured_at": "2026-12-19T00:00:00+00:00",
        "environment": BASE_ENV,
        "source": BASE_SOURCE,
        "policy": {
            "min_repeats": 2,
            "normalization": "per_processed_occurrence",
            "io_tolerance_fraction": 0.0,
            "latency_tolerance_fraction": 0.1,
            "throughput_tolerance_fraction": 0.0,
        },
        "scenarios": [
            {
                "id": scenario_id,
                "path_kind": "skip" if scenario_id == "skip_quota" else "normal",
                "artifact": f"raw/{scenario_id}.json",
            }
            for scenario_id in SCENARIO_IDS
        ],
        "explain": [
            {"id": explain_id, "artifact": f"raw/explain_{explain_id}.json"}
            for explain_id in EXPLAIN_IDS
        ],
        "artifacts": [],
        "coverage": {
            "normal_path": ["single_low", "same_user_burst", "multi_user_burst"],
            "skip_path": ["skip_quota"],
        },
    }
    base_manifest["artifacts"] = [
        _artifact_entry(root, item["artifact"])
        for item in base_manifest["scenarios"] + base_manifest["explain"]
    ]
    _write_json(root / "baseline-manifest.json", base_manifest)

    opt_root = root
    artifacts: list[str] = []
    cand_scenarios: dict[str, dict[str, Any]] = {}
    scenario_entries: list[dict[str, Any]] = []
    for scenario_id in SCENARIO_IDS:
        path_kind = "skip" if scenario_id == "skip_quota" else "normal"
        doc = _scenario(
            scenario_id,
            path_kind,
            environment=CAND_ENV,
            source=CAND_SOURCE,
            io_scale=0.8 if scenario_id == "single_low" else 1.0,
            console_calls=0 if path_kind == "skip" else 5,
        )
        relative = f"optimized/raw/{scenario_id}.json"
        _write_json(root / relative, doc)
        artifacts.append(relative)
        cand_scenarios[scenario_id] = doc
        scenario_entries.append(
            {"id": scenario_id, "path_kind": path_kind, "artifact": relative}
        )

    plans = {
        "claim_query": "Actual Rows 1 Execution Time 0.1 ms Index Scan using ix_task_schedule_due",
        "claim_query_null_revision": "Actual Rows 1 Execution Time 0.1 ms Index Scan using ix_task_schedule_invalid",
        "last_fire_query": "Actual Rows 1 Shared Hit Blocks 2 Index Scan using uq_schedule_fire_occurrence",
        "quota_count_query": "Actual Rows 1 Index Scan using ix_task_schedule_owner",
        "draft_read_query": "Actual Rows 1 Index Scan using uq_task_schedule_draft_idempotency",
    }
    scan_rows = {"claim_query": 1, "claim_query_null_revision": 1, "last_fire_query": 1}
    explain_entries: list[dict[str, Any]] = []
    explains: dict[str, dict[str, Any]] = {}
    for explain_id in EXPLAIN_IDS:
        doc = _explain(
            explain_id,
            environment=CAND_ENV,
            source=CAND_SOURCE,
            plan=plans[explain_id],
            scan_rows=scan_rows.get(explain_id, 1),
        )
        relative = f"optimized/raw/explain_{explain_id}.json"
        _write_json(root / relative, doc)
        artifacts.append(relative)
        explains[explain_id] = doc
        explain_entries.append({"id": explain_id, "artifact": relative})

    summary = {sid: _summary_for(cand_scenarios[sid]) for sid in SCENARIO_IDS}
    gate_payloads: dict[str, dict[str, Any]] = {
        "normal_agentic_fire_io": {
            "normal_scenarios": ["single_low", "same_user_burst", "multi_user_burst"],
            "improved_scenarios": 1,
        },
        "skip_zero_console_material": {
            "console_material_calls": 0,
            "executions_created": 0,
            "sql_calls_per_skipped": summary["skip_quota"]["normalized"]["sql_calls"],
            "baseline_sql_calls_per_skipped": 10.0,
        },
        "claim_query_plan": {
            "claim_query_scan_rows": 1,
            "claim_query_null_revision_scan_rows": 1,
            "uses_existing_index": True,
        },
        "last_fire_query_plan": {
            "index_name": "uq_schedule_fire_occurrence",
            "scan_rows": 1,
            "shared_buffer_hits": 2,
            "shared_buffer_reads": 0,
        },
        "same_moment_batch_latency": {
            "compared_scenarios": ["same_user_burst", "multi_user_burst"],
            "same_user_burst_p95_latency_ms": round(
                float(summary["same_user_burst"]["p95_latency_ms"]), 3
            ),
            "same_user_burst_p99_latency_ms": round(
                float(summary["same_user_burst"]["p99_latency_ms"]), 3
            ),
            "same_user_burst_throughput_occ_per_sec": round(
                float(summary["same_user_burst"]["throughput_occ_per_sec"]), 3
            ),
            "multi_user_burst_p95_latency_ms": round(
                float(summary["multi_user_burst"]["p95_latency_ms"]), 3
            ),
            "multi_user_burst_p99_latency_ms": round(
                float(summary["multi_user_burst"]["p99_latency_ms"]), 3
            ),
            "multi_user_burst_throughput_occ_per_sec": round(
                float(summary["multi_user_burst"]["throughput_occ_per_sec"]), 3
            ),
        },
        "maintenance_bounded_scans": {
            "full_outage_scanning_owners": ["pod-0"],
            "full_outage_scans": 2,
            "full_outage_cycle_cap": 4,
            "lock_held_between_cycles": True,
            "lock_released_after_cancel": True,
            "staggered_ticks_bounded": True,
            "partial_partition_runners": 2,
        },
        "lease_fencing_recheck": {
            "outcome": "LEASE_LOST",
            "post_lock_statement_rechecked": True,
            "business_rows_after": 0,
            "advisory_lock_wait_covered": True,
        },
        "precheck_race_zero_write": {
            "outcome": "PRECHECK_RACED_ALLOW",
            "fires_written": 0,
            "executions_written": 0,
            "pointer_unchanged": True,
            "lease_retained": True,
        },
        "multi_slot_fire_execution_conflict": {
            "attention_reason": "FIRE_CONFLICT",
            "schedule_status": "NEEDS_ATTENTION",
            "executions_written": 0,
            "committed_plan_entries": 0,
            "reused_existing_execution": False,
        },
        "enumeration_truncation": {
            "max_occurrences_end_reason": "EXHAUSTED",
            "max_occurrences_slots": 2,
            "until_slots": 2,
            "until_end_reason": "COMPLETED",
            "fire_entries_le_one": True,
        },
        "draft_read_single_query": {
            "statements": 1,
            "single_statement": True,
            "explain_index_name": "uq_task_schedule_draft_idempotency",
        },
    }
    gate_entries: list[dict[str, Any]] = []
    for gate_id in GATE_IDS:
        doc = {
            "collection_origin": "real",
            "synthetic": False,
            "gate_id": gate_id,
            "environment": CAND_ENV,
            "source": CAND_SOURCE,
            **gate_payloads[gate_id],
        }
        relative = f"optimized/gates/{gate_id}.json"
        _write_json(root / relative, doc)
        artifacts.append(relative)
        gate_entries.append({"id": gate_id, "artifact": relative})

    manifest = {
        "manifest_version": 1,
        "collection_origin": "real",
        "scenario": "scheduled-task-hardening-gate",
        "scenario_mode": "optimized",
        "captured_at": "2026-12-19T00:00:00+00:00",
        "environment": CAND_ENV,
        "source": CAND_SOURCE,
        "policy": POLICY,
        "baseline_manifest": "baseline-manifest.json",
        "scenarios": scenario_entries,
        "explain": explain_entries,
        "gates": gate_entries,
        "artifacts": [_artifact_entry(root, relative) for relative in artifacts],
    }
    if overrides:
        manifest.update(overrides)
    manifest_path = root / "scheduled-task-hardening-gate-manifest.json"
    _write_json(manifest_path, manifest)
    return manifest_path


def _summary_for(document: dict[str, Any]) -> dict[str, Any]:
    repeats = document["repeats"]
    average = lambda values: sum(values) / len(values)  # noqa: E731
    normalized = {
        key: average([float(item["normalized"][key]) for item in repeats])
        for key in (
            "sql_calls",
            "transactions",
            "shared_buffer_reads",
            "shared_buffer_hits",
            "wal_bytes",
            "db_time_ms",
        )
    }
    return {
        "normalized": normalized,
        "throughput_occ_per_sec": average(
            [float(item["metrics"]["throughput_occ_per_sec"]) for item in repeats]
        ),
        "p95_latency_ms": average(
            [float(item["metrics"]["p95_latency_ms"]) for item in repeats]
        ),
        "p99_latency_ms": average(
            [float(item["metrics"]["p99_latency_ms"]) for item in repeats]
        ),
    }


def test_gate_accepts_complete_real_manifest(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    errors, parsed = gate.validate_manifest(manifest)
    assert errors == []
    assert parsed is not None
    assert gate.main(["--manifest", str(manifest)]) == 0


def test_gate_rejects_missing_artifact(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    (tmp_path / "baseline" / "optimized" / "raw" / "single_low.json").unlink()
    errors, _ = gate.validate_manifest(manifest)
    assert any("missing file" in error for error in errors)


def test_gate_rejects_synthetic_candidate_artifact(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    path = tmp_path / "baseline" / "optimized" / "raw" / "same_user_burst.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["synthetic"] = True
    _rewrite_artifact(tmp_path / "baseline", manifest, "optimized/raw/same_user_burst.json", doc)
    errors, _ = gate.validate_manifest(manifest)
    assert any("synthetic" in error or "real" in error for error in errors)


def test_gate_rejects_runtime_environment_drift(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    path = tmp_path / "baseline" / "optimized" / "raw" / "single_low.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["environment"] = {**doc["environment"], "pg_version": "14.0"}
    _rewrite_artifact(tmp_path / "baseline", manifest, "optimized/raw/single_low.json", doc)
    errors, _ = gate.validate_manifest(manifest)
    assert any("environment differs" in error or "pg_version" in error for error in errors)


def test_gate_rejects_io_regression(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    path = tmp_path / "baseline" / "optimized" / "raw" / "same_user_burst.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for repeat in doc["repeats"]:
        repeat["metrics"]["wal_bytes"] *= 1.4
        repeat["metrics"]["shared_buffer_hits"] *= 1.4
        repeat["normalized"]["wal_bytes"] *= 1.4
        repeat["normalized"]["shared_buffer_hits"] *= 1.4
    doc["aggregate"]["normalized"]["wal_bytes"] *= 1.4
    doc["aggregate"]["normalized"]["shared_buffer_hits"] *= 1.4
    _rewrite_artifact(tmp_path / "baseline", manifest, "optimized/raw/same_user_burst.json", doc)
    errors, _ = gate.validate_manifest(manifest)
    assert any("scenario same_user_burst regression" in error for error in errors)


def test_gate_rejects_skip_console_calls(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    path = tmp_path / "baseline" / "optimized" / "raw" / "skip_quota.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for repeat in doc["repeats"]:
        repeat["metrics"]["console_material_calls"] = 1
    doc["aggregate"]["console_material_calls"] = 2
    _rewrite_artifact(tmp_path / "baseline", manifest, "optimized/raw/skip_quota.json", doc)
    errors, _ = gate.validate_manifest(manifest)
    assert any("zero Console material calls" in error for error in errors)


def test_gate_rejects_missing_gate_and_bad_plan(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    path = tmp_path / "baseline" / "optimized" / "raw" / "explain_last_fire_query.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["plan"] = "Actual Rows 1 Seq Scan on schedule_fire"
    _rewrite_artifact(
        tmp_path / "baseline", manifest, "optimized/raw/explain_last_fire_query.json", doc
    )
    errors, _ = gate.validate_manifest(manifest)
    assert any("last_fire_query" in error for error in errors)


def test_gate_rejects_permissive_policy(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["policy"] = {**data["policy"], "throughput_tolerance_fraction": 0.9}
    _write_json(manifest, data)
    errors, _ = gate.validate_manifest(manifest)
    assert any("throughput_tolerance_fraction" in error for error in errors)


def test_gate_rejects_lease_outcome_mismatch(gate: Any, tmp_path: Path) -> None:
    manifest = _write_fixture(tmp_path)
    path = tmp_path / "baseline" / "optimized" / "gates" / "lease_fencing_recheck.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["outcome"] = "WRITTEN"
    _rewrite_artifact(
        tmp_path / "baseline", manifest, "optimized/gates/lease_fencing_recheck.json", doc
    )
    errors, _ = gate.validate_manifest(manifest)
    assert any("lease_fencing_recheck" in error for error in errors)


def test_comparator_supports_noise_floors_but_rejects_real_regression(
    baseline_verifier: Any,
) -> None:
    base = _scenario("single_low", "normal", environment=BASE_ENV, source=BASE_SOURCE)
    noisy = copy.deepcopy(base)
    noisy["repeats"][0]["normalized"]["shared_buffer_reads"] = 2.2
    noisy["repeats"][1]["normalized"]["shared_buffer_reads"] = 2.2
    noisy["repeats"][0]["normalized"]["db_time_ms"] = 5.3
    noisy["repeats"][1]["normalized"]["db_time_ms"] = 5.3
    strict_errors = baseline_verifier.compare_scenario_documents(base, noisy)
    assert any("shared_buffer_reads" in error for error in strict_errors)
    assert any("db_time_ms" in error for error in strict_errors)
    assert (
        baseline_verifier.compare_scenario_documents(base, noisy, policy=POLICY) == []
    )
    degraded = copy.deepcopy(base)
    for repeat in degraded["repeats"]:
        repeat["normalized"]["wal_bytes"] *= 1.5
        repeat["metrics"]["wal_bytes"] *= 1.5
    degraded["aggregate"]["normalized"]["wal_bytes"] *= 1.5
    errors = baseline_verifier.compare_scenario_documents(base, degraded, policy=POLICY)
    assert any("wal_bytes" in error for error in errors)
