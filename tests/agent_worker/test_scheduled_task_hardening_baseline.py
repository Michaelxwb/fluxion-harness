from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFIER_PATH = REPO_ROOT / "scripts" / "verify_scheduled_task_hardening_baseline.py"
SOURCE = {"revision": "abc123", "digest": "a" * 64, "git_dirty": False}
ENVIRONMENT = {
    "pg_version": "15.18",
    "redis_version": "6.2.20",
    "redis_role": "master",
    "os": "test-os",
    "machine": "arm64",
    "cpu_count": 4,
    "python": "3.12",
    "source": SOURCE,
    "workspace": {"digest": "b" * 64, "git_dirty": False},
}


def _load_verifier() -> Any:
    spec = importlib.util.spec_from_file_location(
        "scheduled_hardening_baseline_verifier", VERIFIER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def verifier() -> Any:
    return _load_verifier()


def _repeat(path_kind: str, *, index: int = 0, io_scale: float = 1.0) -> dict[str, Any]:
    if path_kind == "normal":
        succeeded, skipped, executions = 5, 0, 5
    else:
        succeeded, skipped, executions = 0, 5, 0
    metrics = {
        "sql_calls": 50 * io_scale,
        "transactions": 20 * io_scale,
        "pg_stat_statements_calls": 45,
        "shared_buffer_hits": 100,
        "shared_buffer_reads": 10 * io_scale,
        "wal_bytes": 500 * io_scale,
        "db_time_ms": 25.0 * io_scale,
        "console_material_calls": 5,
        "wall_seconds": 0.1,
        "throughput_occ_per_sec": 50.0,
        "p95_latency_ms": 5.0,
        "p99_latency_ms": 6.0,
    }
    normalized = {
        key: metrics[key] / max(1, succeeded if path_kind == "normal" else skipped)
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
        "repeat": index + 1,
        "occurrences_succeeded": succeeded,
        "occurrences_skipped": skipped,
        "executions_created": executions,
        "metrics": metrics,
        "normalized": normalized,
        "collection_started_at": "2026-12-19T00:00:00+00:00",
        "collection_finished_at": "2026-12-19T00:00:01+00:00",
    }


def _scenario_artifact(scenario_id: str, path_kind: str, **repeat_kwargs: Any) -> dict[str, Any]:
    repeats = [_repeat(path_kind, index=0), _repeat(path_kind, index=1, **repeat_kwargs)]
    succeeded = sum(item["occurrences_succeeded"] for item in repeats)
    skipped = sum(item["occurrences_skipped"] for item in repeats)
    executions = sum(item["executions_created"] for item in repeats)
    denominator = succeeded if path_kind == "normal" else skipped
    normalized = {}
    for key in (
        "sql_calls",
        "transactions",
        "shared_buffer_reads",
        "shared_buffer_hits",
        "wal_bytes",
        "db_time_ms",
    ):
        normalized[key] = sum(item["metrics"][key] for item in repeats) / denominator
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
            "console_material_calls": sum(item["metrics"]["console_material_calls"] for item in repeats),
        },
        "environment": ENVIRONMENT,
        "source": SOURCE,
    }


def _explain(explain_id: str) -> dict[str, Any]:
    return {
        "collection_origin": "real",
        "synthetic": False,
        "explain_id": explain_id,
        "explain_analyze_buffers": True,
        "sql": "SELECT 1",
        "plan": "Execution Time: 1.0 ms Buffers: shared hit=1",
        "execution_time_ms": 1.0,
        "scan_rows": 1,
        "shared_buffer_hits": 1,
        "shared_buffer_reads": 0,
        "environment": ENVIRONMENT,
        "source": SOURCE,
    }


def _write_manifest(tmp_path: Path, *, overrides: dict[str, Any] | None = None) -> Path:
    raw = tmp_path / "baseline" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    artifacts: list[dict[str, Any]] = []
    scenarios = []
    for scenario_id, path_kind in (
        ("single_low", "normal"),
        ("same_user_burst", "normal"),
        ("multi_user_burst", "normal"),
        ("skip_quota", "skip"),
    ):
        relative = f"raw/{scenario_id}.json"
        doc = _scenario_artifact(scenario_id, path_kind)
        target = tmp_path / "baseline" / relative
        target.write_text(json.dumps(doc), encoding="utf-8")
        artifacts.append(
            {
                "path": relative,
                "sha256": __import__("hashlib").sha256(target.read_bytes()).hexdigest(),
                "bytes": target.stat().st_size,
            }
        )
        scenarios.append({"id": scenario_id, "path_kind": path_kind, "artifact": relative})
    explain = []
    for explain_id in (
        "claim_query",
        "claim_query_null_revision",
        "last_fire_query",
        "quota_count_query",
        "draft_read_query",
    ):
        relative = f"raw/explain_{explain_id}.json"
        doc = _explain(explain_id)
        target = tmp_path / "baseline" / relative
        target.write_text(json.dumps(doc), encoding="utf-8")
        artifacts.append(
            {
                "path": relative,
                "sha256": __import__("hashlib").sha256(target.read_bytes()).hexdigest(),
                "bytes": target.stat().st_size,
            }
        )
        explain.append({"id": explain_id, "artifact": relative})
    manifest = {
        "manifest_version": 1,
        "collection_origin": "real",
        "scenario": "scheduled-task-hardening-baseline",
        "scenario_mode": "baseline",
        "captured_at": "2026-12-19T00:00:00+00:00",
        "environment": ENVIRONMENT,
        "source": SOURCE,
        "policy": {
            "min_repeats": 2,
            "normalization": "per_processed_occurrence",
            "io_tolerance_fraction": 0.0,
            "latency_tolerance_fraction": 0.1,
            "throughput_tolerance_fraction": 0.0,
        },
        "scenarios": scenarios,
        "explain": explain,
        "artifacts": artifacts,
        "coverage": {"normal_path": ["single_low"], "skip_path": ["skip_quota"]},
    }
    if overrides:
        manifest.update(overrides)
    path = tmp_path / "baseline" / "baseline-manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_validator_accepts_complete_real_manifest(verifier: Any, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path)
    errors, parsed = verifier.validate_manifest(manifest)
    assert errors == []
    assert parsed is not None
    assert set(parsed["scenarios"]) == {
        "single_low",
        "same_user_burst",
        "multi_user_burst",
        "skip_quota",
    }


def test_validator_rejects_missing_artifact(verifier: Any, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path)
    data = json.loads(manifest.read_text())
    data["artifacts"][0]["path"] = "raw/missing.json"
    manifest.write_text(json.dumps(data))
    errors, _ = verifier.validate_manifest(manifest)
    assert any("missing" in error for error in errors)


def test_validator_rejects_empty_samples(verifier: Any, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path)
    artifact = tmp_path / "baseline" / "raw" / "single_low.json"
    doc = json.loads(artifact.read_text())
    doc["repeats"] = []
    artifact.write_text(json.dumps(doc))
    data = json.loads(manifest.read_text())
    payload = artifact.read_bytes()
    for entry in data["artifacts"]:
        if entry["path"] == "raw/single_low.json":
            entry["sha256"] = __import__("hashlib").sha256(payload).hexdigest()
            entry["bytes"] = len(payload)
    manifest.write_text(json.dumps(data))
    errors, _ = verifier.validate_manifest(manifest)
    assert any("repeats" in error for error in errors)


def test_validator_rejects_environment_version_mismatch(
    verifier: Any, tmp_path: Path
) -> None:
    manifest = _write_manifest(tmp_path)
    data = json.loads(manifest.read_text())
    data["environment"]["pg_version"] = "14.0"
    manifest.write_text(json.dumps(data))
    errors, _ = verifier.validate_manifest(manifest)
    assert any("pg_version" in error for error in errors)


def test_validator_rejects_synthetic_artifact(verifier: Any, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path)
    artifact = tmp_path / "baseline" / "raw" / "same_user_burst.json"
    doc = json.loads(artifact.read_text())
    doc["collection_origin"] = "synthetic"
    doc["synthetic"] = True
    artifact.write_text(json.dumps(doc))
    data = json.loads(manifest.read_text())
    payload = artifact.read_bytes()
    for entry in data["artifacts"]:
        if entry["path"] == "raw/same_user_burst.json":
            entry["sha256"] = __import__("hashlib").sha256(payload).hexdigest()
            entry["bytes"] = len(payload)
    manifest.write_text(json.dumps(data))
    errors, _ = verifier.validate_manifest(manifest)
    assert any("real" in error or "synthetic" in error for error in errors)


def test_validator_rejects_mixed_normal_and_skip(verifier: Any, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path)
    artifact = tmp_path / "baseline" / "raw" / "single_low.json"
    doc = json.loads(artifact.read_text())
    doc["repeats"][0]["occurrences_skipped"] = 1
    artifact.write_text(json.dumps(doc))
    data = json.loads(manifest.read_text())
    payload = artifact.read_bytes()
    for entry in data["artifacts"]:
        if entry["path"] == "raw/single_low.json":
            entry["sha256"] = __import__("hashlib").sha256(payload).hexdigest()
            entry["bytes"] = len(payload)
    manifest.write_text(json.dumps(data))
    errors, _ = verifier.validate_manifest(manifest)
    assert any("mixes skipped" in error for error in errors)


def test_validator_rejects_missing_explain_buffers(verifier: Any, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path)
    artifact = tmp_path / "baseline" / "raw" / "explain_claim_query.json"
    doc = json.loads(artifact.read_text())
    doc["explain_analyze_buffers"] = False
    artifact.write_text(json.dumps(doc))
    data = json.loads(manifest.read_text())
    payload = artifact.read_bytes()
    for entry in data["artifacts"]:
        if entry["path"] == "raw/explain_claim_query.json":
            entry["sha256"] = __import__("hashlib").sha256(payload).hexdigest()
            entry["bytes"] = len(payload)
    manifest.write_text(json.dumps(data))
    errors, _ = verifier.validate_manifest(manifest)
    assert any("ANALYZE" in error for error in errors)


def test_compare_rejects_regression_and_accepts_non_regression(verifier: Any) -> None:
    baseline = _scenario_artifact("single_low", "normal")
    candidate = copy.deepcopy(baseline)
    assert verifier.compare_scenario_documents(baseline, candidate) == []
    degraded = _scenario_artifact("single_low", "normal", io_scale=1.5)
    errors = verifier.compare_scenario_documents(baseline, degraded)
    assert any("regressed" in error for error in errors)
