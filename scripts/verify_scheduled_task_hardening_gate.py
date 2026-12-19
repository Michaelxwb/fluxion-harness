#!/usr/bin/env python3
"""Verify the real optimized scheduled-task-hardening S-11 gate manifest.

Fails closed on missing/forged/synthetic artifacts, missing baseline or gate
evidence, runtime environment drift, version/source mismatch, or any hard gate
regression. Never invokes pytest and never reads production data.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MANIFEST_VERSION = 1
SCENARIO = "scheduled-task-hardening-gate"
SCENARIO_MODE = "optimized"
REQUIRED_SCENARIOS: dict[str, str] = {
    "single_low": "normal",
    "same_user_burst": "normal",
    "multi_user_burst": "normal",
    "skip_quota": "skip",
}
REQUIRED_EXPLAINS = (
    "claim_query",
    "claim_query_null_revision",
    "last_fire_query",
    "quota_count_query",
    "draft_read_query",
)
GATE_IDS = (
    "normal_agentic_fire_io",
    "skip_zero_console_material",
    "maintenance_bounded_scans",
    "claim_query_plan",
    "last_fire_query_plan",
    "same_moment_batch_latency",
    "lease_fencing_recheck",
    "precheck_race_zero_write",
    "multi_slot_fire_execution_conflict",
    "enumeration_truncation",
    "draft_read_single_query",
)
RUNTIME_ENVIRONMENT_KEYS = (
    "pg_version",
    "redis_version",
    "redis_role",
    "os",
    "machine",
    "cpu_count",
    "python",
)
REQUIRED_REPEAT_METRICS = (
    "sql_calls",
    "transactions",
    "shared_buffer_reads",
    "shared_buffer_hits",
    "wal_bytes",
    "db_time_ms",
    "throughput_occ_per_sec",
    "p95_latency_ms",
    "p99_latency_ms",
    "console_material_calls",
    "wall_seconds",
)
NORMALIZED_KEYS = (
    "sql_calls",
    "transactions",
    "shared_buffer_reads",
    "shared_buffer_hits",
    "wal_bytes",
    "db_time_ms",
)
DEFAULT_POLICY = {
    "min_repeats": 2,
    "normalization": "per_processed_occurrence",
    "io_tolerance_fraction": 0.0,
    "latency_tolerance_fraction": 0.1,
    "throughput_tolerance_fraction": 0.0,
    "shared_buffer_reads_absolute_tolerance": 0.0,
    "db_time_absolute_tolerance_ms": 0.0,
}
MAX_BUFFER_READS_ABSOLUTE_TOLERANCE = 0.0
MAX_DB_TIME_ABSOLUTE_TOLERANCE_MS = 0.0
MAX_LATENCY_TOLERANCE_FRACTION = 0.10
MAX_THROUGHPUT_TOLERANCE_FRACTION = 0.0
LEASE_LOST_OUTCOME = "LEASE_LOST"


def _load_baseline_verifier() -> Any:
    path = REPO_ROOT / "scripts" / "verify_scheduled_task_hardening_baseline.py"
    spec = importlib.util.spec_from_file_location(
        "scheduled_task_hardening_baseline_for_gate", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("baseline verifier unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BASELINE = _load_baseline_verifier()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _non_negative(value: Any) -> bool:
    return _is_number(value) and float(value) >= 0.0


def _resolve_artifact(manifest_dir: Path, relative: Any) -> tuple[Path | None, str | None]:
    if not isinstance(relative, str) or not relative.strip():
        return None, "artifact path missing"
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None, f"artifact path escapes manifest directory: {relative}"
    resolved = (manifest_dir / candidate).resolve()
    try:
        resolved.relative_to(manifest_dir.resolve())
    except ValueError:
        return None, f"artifact path escapes manifest directory: {relative}"
    return resolved, None


def _runtime_environment(environment: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(environment, Mapping):
        return {}
    return {key: environment.get(key) for key in RUNTIME_ENVIRONMENT_KEYS}


def _check_environment(manifest: Mapping[str, Any], errors: list[str]) -> dict[str, Any] | None:
    env = manifest.get("environment")
    if not isinstance(env, Mapping):
        errors.append("manifest.environment missing")
        return None
    value = dict(env)
    if not str(value.get("pg_version") or "").startswith("15."):
        errors.append("environment.pg_version must be 15.x")
    if not str(value.get("redis_version") or "").startswith("6.2."):
        errors.append("environment.redis_version must be 6.2.x")
    if value.get("redis_role") != "master":
        errors.append("environment.redis_role must be master")
    if not isinstance(value.get("os"), str) or not value["os"].strip():
        errors.append("environment.os missing")
    if not isinstance(value.get("python"), str) or not value["python"].strip():
        errors.append("environment.python missing")
    if not isinstance(value.get("cpu_count"), int) or value["cpu_count"] <= 0:
        errors.append("environment.cpu_count invalid")
    source = value.get("source")
    if not isinstance(source, Mapping):
        errors.append("environment.source missing")
    else:
        if not isinstance(source.get("revision"), str) or not source["revision"].strip():
            errors.append("environment.source.revision missing")
        if not isinstance(source.get("digest"), str) or len(source["digest"]) != 64:
            errors.append("environment.source.digest invalid")
    workspace = value.get("workspace")
    if not isinstance(workspace, Mapping) or not isinstance(workspace.get("digest"), str) or len(
        str(workspace.get("digest"))
    ) != 64:
        errors.append("environment.workspace.digest invalid")
    return value


def _check_source(manifest: Mapping[str, Any], errors: list[str]) -> None:
    source = manifest.get("source")
    if not isinstance(source, Mapping):
        errors.append("manifest.source missing")
        return
    revision = source.get("revision")
    if not isinstance(revision, str) or not revision.strip() or revision == "unknown":
        errors.append("manifest.source.revision missing")
    digest = source.get("digest")
    if not isinstance(digest, str) or len(digest) != 64:
        errors.append("manifest.source.digest invalid")
    environment = manifest.get("environment")
    if isinstance(environment, Mapping) and environment.get("source") != source:
        errors.append("manifest.source differs from environment.source")


def _check_policy(manifest: Mapping[str, Any], errors: list[str]) -> dict[str, Any]:
    policy = manifest.get("policy")
    if not isinstance(policy, Mapping):
        errors.append("manifest.policy missing")
        return dict(DEFAULT_POLICY)
    values = {**DEFAULT_POLICY, **dict(policy)}
    min_repeats = values.get("min_repeats")
    if not isinstance(min_repeats, int) or isinstance(min_repeats, bool) or min_repeats < 2:
        errors.append("policy.min_repeats must be >= 2")
    if values.get("normalization") != "per_processed_occurrence":
        errors.append("policy.normalization must be per_processed_occurrence")
    for key in (
        "io_tolerance_fraction",
        "latency_tolerance_fraction",
        "throughput_tolerance_fraction",
        "shared_buffer_reads_absolute_tolerance",
        "db_time_absolute_tolerance_ms",
    ):
        if not _non_negative(values.get(key)):
            errors.append(f"policy.{key} invalid")
    if float(values.get("io_tolerance_fraction", 0.0)) != 0.0:
        errors.append("policy.io_tolerance_fraction must be 0 (no IO regression tolerance)")
    if (
        float(values.get("shared_buffer_reads_absolute_tolerance", 0.0))
        > MAX_BUFFER_READS_ABSOLUTE_TOLERANCE
    ):
        errors.append(
            "policy.shared_buffer_reads_absolute_tolerance exceeds near-zero "
            f"noise floor {MAX_BUFFER_READS_ABSOLUTE_TOLERANCE}"
        )
    if (
        float(values.get("db_time_absolute_tolerance_ms", 0.0))
        > MAX_DB_TIME_ABSOLUTE_TOLERANCE_MS
    ):
        errors.append(
            "policy.db_time_absolute_tolerance_ms exceeds sub-millisecond "
            f"noise floor {MAX_DB_TIME_ABSOLUTE_TOLERANCE_MS}"
        )
    if (
        float(values.get("latency_tolerance_fraction", 0.0))
        > MAX_LATENCY_TOLERANCE_FRACTION
    ):
        errors.append("policy.latency_tolerance_fraction too permissive")
    if float(values.get("throughput_tolerance_fraction", 0.0)) != 0.0:
        errors.append("policy.throughput_tolerance_fraction must be 0 (no throughput regression tolerance)")
    return values


def _artifact_index(
    manifest: Mapping[str, Any],
    manifest_dir: Path,
    *,
    environment: Mapping[str, Any] | None,
    source: Mapping[str, Any] | None,
    errors: list[str],
) -> dict[str, dict[str, Any]]:
    raw = manifest.get("artifacts")
    if not isinstance(raw, list) or not raw:
        errors.append("manifest.artifacts must be a non-empty list")
        return {}
    docs: dict[str, dict[str, Any]] = {}
    for index, entry in enumerate(raw):
        label = f"artifacts[{index}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{label} must be a mapping")
            continue
        relative = entry.get("path")
        path, path_error = _resolve_artifact(manifest_dir, relative)
        if path_error or path is None:
            errors.append(f"{label}: {path_error}")
            continue
        key = str(relative)
        if key in docs:
            errors.append(f"{label} duplicate artifact path: {key}")
            continue
        if not path.is_file():
            errors.append(f"{label} missing file: {key}")
            continue
        size = path.stat().st_size
        if entry.get("bytes") != size:
            errors.append(f"{label} byte size mismatch: {key}")
            continue
        if entry.get("sha256") != _sha256(path):
            errors.append(f"{label} sha256 mismatch: {key}")
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{label} invalid JSON artifact: {type(exc).__name__}")
            continue
        if not isinstance(document, dict):
            errors.append(f"{label} artifact root must be an object")
            continue
        if document.get("collection_origin") != "real" or document.get("synthetic") is True:
            errors.append(f"{label} must be a real artifact, not synthetic")
            continue
        notes = str(document.get("notes") or "").lower()
        if "synthetic" in notes or "forged" in notes:
            errors.append(f"{label} synthetic/forged notes are not accepted")
            continue
        if environment is not None and document.get("environment") != dict(environment):
            errors.append(f"{label} environment differs from manifest")
            continue
        if source is not None and document.get("source") != dict(source):
            errors.append(f"{label} source differs from manifest")
            continue
        docs[key] = document
    return docs


def _compare_normal_gates(
    baseline_scenarios: Mapping[str, dict[str, Any]],
    candidate_scenarios: Mapping[str, dict[str, Any]],
    *,
    policy: Mapping[str, Any],
    errors: list[str],
) -> dict[str, dict[str, Any]]:
    comparisons: dict[str, dict[str, Any]] = {}
    for scenario_id, _path_kind in REQUIRED_SCENARIOS.items():
        baseline = baseline_scenarios.get(scenario_id)
        candidate = candidate_scenarios.get(scenario_id)
        if baseline is None or candidate is None:
            continue
        compare_errors = BASELINE.compare_scenario_documents(
            baseline, candidate, policy=policy
        )
        comparisons[scenario_id] = {
            "errors": compare_errors,
            "baseline": BASELINE._scenario_summary(baseline),
            "candidate": BASELINE._scenario_summary(candidate),
        }
        for error in compare_errors:
            errors.append(f"scenario {scenario_id} regression: {error}")
    return comparisons


def _check_gate_normal_io(
    gate: Mapping[str, Any],
    comparisons: Mapping[str, Mapping[str, Any]],
    errors: list[str],
) -> None:
    scenarios = gate.get("normal_scenarios")
    if not isinstance(scenarios, list) or set(scenarios) != {
        "single_low",
        "same_user_burst",
        "multi_user_burst",
    }:
        errors.append("gate normal_agentic_fire_io missing normal scenario coverage")
        return
    improved = 0
    for scenario_id in ("single_low", "same_user_burst", "multi_user_burst"):
        item = comparisons.get(scenario_id)
        if not item:
            errors.append(f"gate normal_agentic_fire_io missing comparison: {scenario_id}")
            continue
        base = item["baseline"]["normalized"]
        cand = item["candidate"]["normalized"]
        base_total = sum(float(base[key]) for key in NORMALIZED_KEYS)
        cand_total = sum(float(cand[key]) for key in NORMALIZED_KEYS)
        if cand_total > base_total + 1e-9:
            errors.append(
                f"gate normal_agentic_fire_io regressed in {scenario_id}: "
                f"baseline_io={base_total} candidate_io={cand_total}"
            )
        if cand_total < base_total - 1e-9:
            improved += 1
    if int(gate.get("improved_scenarios", -1)) != improved:
        errors.append("gate normal_agentic_fire_io improved_scenarios mismatch")
    if improved <= 0:
        errors.append("gate normal_agentic_fire_io requires at least one improved scenario")


def _check_gate_skip(
    gate: Mapping[str, Any],
    baseline_scenarios: Mapping[str, dict[str, Any]],
    candidate_scenarios: Mapping[str, dict[str, Any]],
    errors: list[str],
    *,
    comparison: Mapping[str, Any] | None = None,
) -> None:
    doc = candidate_scenarios.get("skip_quota")
    base_doc = baseline_scenarios.get("skip_quota")
    if doc is None:
        errors.append("gate skip_zero_console_material missing skip scenario")
        return
    if comparison is None:
        errors.append("gate skip_zero_console_material missing baseline comparison")
    elif comparison.get("errors"):
        for error in comparison["errors"]:
            errors.append(f"gate skip_zero_console_material regression: {error}")
    if int(doc.get("aggregate", {}).get("console_material_calls", -1)) != 0:
        errors.append("skip path must make zero Console material calls")
    if int(doc.get("aggregate", {}).get("executions_created", -1)) != 0:
        errors.append("skip path must create zero executions")
    if int(doc.get("aggregate", {}).get("occurrences_skipped", 0)) <= 0:
        errors.append("skip path requires skipped occurrences")
    for repeat in doc.get("repeats", []):
        if int(repeat.get("metrics", {}).get("console_material_calls", -1)) != 0:
            errors.append("skip path repeat made Console material calls")
    if gate.get("console_material_calls") != 0:
        errors.append("gate skip_zero_console_material records non-zero Console calls")
    if gate.get("executions_created") != 0:
        errors.append("gate skip_zero_console_material records created executions")
    sql_calls = gate.get("sql_calls_per_skipped")
    if not (_is_number(sql_calls) and float(sql_calls) > 0):
        errors.append("gate skip_zero_console_material missing SQL evidence")
    elif base_doc is not None:
        baseline_sql = BASELINE._scenario_summary(base_doc)["normalized"]["sql_calls"]
        if gate.get("baseline_sql_calls_per_skipped") is None or abs(
            float(gate["baseline_sql_calls_per_skipped"]) - baseline_sql
        ) > 1e-6:
            errors.append(
                "gate skip_zero_console_material baseline SQL evidence mismatch"
            )
        if float(sql_calls) > baseline_sql + 1e-9:
            errors.append(
                "gate skip_zero_console_material SQL calls increased: "
                f"baseline={baseline_sql} candidate={sql_calls}"
            )


def _plan_text(explain: Mapping[str, Any]) -> str:
    plan = explain.get("plan")
    if isinstance(plan, str):
        return plan
    return json.dumps(plan, ensure_ascii=False)


def _check_gate_claim_plan(
    gate: Mapping[str, Any],
    explains: Mapping[str, dict[str, Any]],
    errors: list[str],
) -> None:
    for explain_id in ("claim_query", "claim_query_null_revision"):
        explain = explains.get(explain_id)
        if explain is None:
            errors.append(f"gate claim_query_plan missing explain: {explain_id}")
            continue
        plan = _plan_text(explain)
        if "Index Scan" not in plan and "Index Only Scan" not in plan and "Bitmap Index Scan" not in plan:
            errors.append(f"{explain_id} plan must use an index scan")
        if "Seq Scan" in plan:
            errors.append(f"{explain_id} plan must not use Seq Scan")
        if int(explain.get("scan_rows", 999999)) > 64:
            errors.append(f"{explain_id} scan_rows exceeds bounded claim threshold")
    expected = {
        "claim_query_scan_rows": explains.get("claim_query", {}).get("scan_rows"),
        "claim_query_null_revision_scan_rows": explains.get(
            "claim_query_null_revision", {}
        ).get("scan_rows"),
    }
    for key, value in expected.items():
        if gate.get(key) != value:
            errors.append(f"gate claim_query_plan {key} mismatch")
    if gate.get("uses_existing_index") is not True:
        errors.append("gate claim_query_plan must use existing index")


def _check_gate_last_fire(
    gate: Mapping[str, Any],
    explains: Mapping[str, dict[str, Any]],
    errors: list[str],
) -> None:
    explain = explains.get("last_fire_query")
    if explain is None:
        errors.append("gate last_fire_query_plan missing explain")
        return
    plan = _plan_text(explain)
    if "Index Scan" not in plan:
        errors.append("last_fire_query_plan must use an index scan")
    if "uq_schedule_fire_occurrence" not in plan and "ix_schedule_fire_schedule_scheduled" not in plan:
        errors.append("last_fire_query_plan must reuse an existing Fire index")
    for key in ("scan_rows", "shared_buffer_hits", "shared_buffer_reads"):
        if gate.get(key) != explain.get(key):
            errors.append(f"gate last_fire_query_plan {key} mismatch")
    if int(explain.get("shared_buffer_reads", 0)) != 0:
        errors.append("last_fire_query_plan should not read shared buffers in hot plan")
    if int(explain.get("scan_rows", 999999)) > 128:
        errors.append("last_fire_query_plan scan_rows exceeded half")
    if gate.get("index_name") not in plan:
        errors.append("gate last_fire_query_plan index_name missing from plan")


def _check_gate_batch_latency(
    gate: Mapping[str, Any],
    comparisons: Mapping[str, Mapping[str, Any]],
    errors: list[str],
) -> None:
    scenarios = gate.get("compared_scenarios")
    if not isinstance(scenarios, list) or set(scenarios) != {"same_user_burst", "multi_user_burst"}:
        errors.append("gate same_moment_batch_latency coverage invalid")
        return
    for scenario_id in ("same_user_burst", "multi_user_burst"):
        item = comparisons.get(scenario_id)
        if item is None:
            errors.append(f"gate same_moment_batch_latency missing {scenario_id}")
            continue
        if any(error.startswith(("p95_latency_ms ", "p99_latency_ms ", "throughput "))
               for error in item["errors"]):
            errors.append(f"gate same_moment_batch_latency regression in {scenario_id}")
        candidate = item["candidate"]
        if gate.get(f"{scenario_id}_p95_latency_ms") != round(
            float(candidate["p95_latency_ms"]), 3
        ):
            errors.append(f"gate same_moment_batch_latency {scenario_id} p95 mismatch")
        if gate.get(f"{scenario_id}_p99_latency_ms") != round(
            float(candidate["p99_latency_ms"]), 3
        ):
            errors.append(f"gate same_moment_batch_latency {scenario_id} p99 mismatch")
        if gate.get(f"{scenario_id}_throughput_occ_per_sec") != round(
            float(candidate["throughput_occ_per_sec"]), 3
        ):
            errors.append(f"gate same_moment_batch_latency {scenario_id} throughput mismatch")


def _check_gate_lease(gate: Mapping[str, Any], errors: list[str]) -> None:
    if gate.get("outcome") != LEASE_LOST_OUTCOME:
        errors.append(
            f"gate lease_fencing_recheck must record {LEASE_LOST_OUTCOME}"
        )
    if gate.get("post_lock_statement_rechecked") is not True:
        errors.append("gate lease_fencing_recheck missing post-lock new statement recheck")
    if int(gate.get("business_rows_after", -1)) != 0:
        errors.append("gate lease_fencing_recheck must leave zero business rows")
    if gate.get("advisory_lock_wait_covered") is not True:
        errors.append("gate lease_fencing_recheck missing quota advisory lock wait coverage")


def _check_gate_precheck(gate: Mapping[str, Any], errors: list[str]) -> None:
    if gate.get("outcome") != "PRECHECK_RACED_ALLOW":
        errors.append("gate precheck_race_zero_write outcome mismatch")
    for key in ("fires_written", "executions_written"):
        if int(gate.get(key, -1)) != 0:
            errors.append(f"gate precheck_race_zero_write {key} must be zero")
    for key in ("pointer_unchanged", "lease_retained"):
        if gate.get(key) is not True:
            errors.append(f"gate precheck_race_zero_write {key} must be true")


def _check_gate_conflict(gate: Mapping[str, Any], errors: list[str]) -> None:
    if gate.get("attention_reason") != "FIRE_CONFLICT":
        errors.append("gate multi_slot_fire_execution_conflict attention reason mismatch")
    if gate.get("schedule_status") != "NEEDS_ATTENTION":
        errors.append("gate multi_slot_fire_execution_conflict status mismatch")
    if int(gate.get("executions_written", -1)) != 0:
        errors.append("gate multi_slot_fire_execution_conflict must not create executions")
    if int(gate.get("committed_plan_entries", -1)) != 0:
        errors.append("gate multi_slot_fire_execution_conflict must roll back plan entries")
    if gate.get("reused_existing_execution") is not False:
        errors.append("gate multi_slot_fire_execution_conflict reused existing execution")


def _check_gate_enumeration(gate: Mapping[str, Any], errors: list[str]) -> None:
    if gate.get("max_occurrences_end_reason") != "EXHAUSTED":
        errors.append("gate enumeration_truncation max_occurrences end_reason mismatch")
    if int(gate.get("max_occurrences_slots", -1)) != 2:
        errors.append("gate enumeration_truncation max_occurrences slot bound mismatch")
    if gate.get("until_end_reason") != "COMPLETED":
        errors.append("gate enumeration_truncation until end_reason mismatch")
    if not (_is_number(gate.get("until_slots")) and float(gate["until_slots"]) >= 1):
        errors.append("gate enumeration_truncation until slots invalid")
    if gate.get("fire_entries_le_one") is not True:
        errors.append("gate enumeration_truncation must keep at most one FIRE entry")


def _check_gate_maintenance(gate: Mapping[str, Any], errors: list[str]) -> None:
    owners = gate.get("full_outage_scanning_owners")
    if not isinstance(owners, list) or len(set(owners)) != 1:
        errors.append("gate maintenance_bounded_scans must observe exactly one owner")
    scans = gate.get("full_outage_scans")
    cap = gate.get("full_outage_cycle_cap")
    if not (isinstance(scans, int) and isinstance(cap, int) and 1 <= scans <= cap):
        errors.append("gate maintenance_bounded_scans full outage scans exceeded bound")
    if gate.get("lock_held_between_cycles") is not True:
        errors.append("gate maintenance_bounded_scans lock not held between cycles")
    if gate.get("lock_released_after_cancel") is not True:
        errors.append("gate maintenance_bounded_scans lock not released after cancel")
    if gate.get("staggered_ticks_bounded") is not True:
        errors.append("gate maintenance_bounded_scans staggered ticks not bounded")
    runners = gate.get("partial_partition_runners")
    if not (isinstance(runners, int) and 1 <= runners <= 2):
        errors.append("gate maintenance_bounded_scans partition runners exceeded bound")


def _check_gate_draft(
    gate: Mapping[str, Any],
    explains: Mapping[str, dict[str, Any]],
    errors: list[str],
) -> None:
    if int(gate.get("statements", -1)) != 1:
        errors.append("gate draft_read_single_query must record one statement")
    if gate.get("single_statement") is not True:
        errors.append("gate draft_read_single_query must record single_statement=true")
    explain = explains.get("draft_read_query")
    if explain is None:
        errors.append("gate draft_read_single_query missing draft explain")
        return
    plan = _plan_text(explain)
    if "Index Scan" not in plan:
        errors.append("draft_read_query must use an index scan")
    if gate.get("explain_index_name") not in plan:
        errors.append("gate draft_read_single_query index name missing from plan")


def validate_manifest(
    manifest_path: Path,
) -> tuple[list[str], dict[str, Any] | None]:
    if not manifest_path.is_file():
        return [f"manifest missing: {manifest_path}"], None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"manifest invalid JSON: {type(exc).__name__}"], None
    if not isinstance(manifest, dict):
        return ["manifest root must be an object"], None
    errors: list[str] = []
    manifest_dir = manifest_path.resolve().parent
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        errors.append("manifest_version unsupported")
    if manifest.get("collection_origin") != "real":
        errors.append("manifest.collection_origin must be real")
    if manifest.get("scenario") != SCENARIO:
        errors.append(f"manifest.scenario must be {SCENARIO}")
    if manifest.get("scenario_mode") != SCENARIO_MODE:
        errors.append(f"manifest.scenario_mode must be {SCENARIO_MODE}")
    if not isinstance(manifest.get("captured_at"), str) or not manifest["captured_at"].strip():
        errors.append("manifest.captured_at missing")
    environment = _check_environment(manifest, errors)
    _check_source(manifest, errors)
    if "policy" in manifest:
        offending = (
            ", ".join(sorted(manifest["policy"])) if isinstance(manifest.get("policy"), Mapping) else "policy"
        )
        errors.append(
            "candidate manifest must not define policy; reference baseline-manifest.json"
            f" (offending keys: {offending})"
        )
    if manifest.get("policy_source") != "baseline-manifest.json":
        errors.append("manifest.policy_source must reference baseline-manifest.json")

    baseline_relative = manifest.get("baseline_manifest")
    baseline_path, baseline_error = _resolve_artifact(manifest_dir, baseline_relative)
    baseline_scenarios: dict[str, dict[str, Any]] = {}
    baseline_manifest: Mapping[str, Any] | None = None
    policy: dict[str, Any] = dict(DEFAULT_POLICY)
    if baseline_error or baseline_path is None:
        errors.append(f"manifest.baseline_manifest invalid: {baseline_error}")
    else:
        baseline_errors, baseline_parsed = BASELINE.validate_manifest(baseline_path)
        for error in baseline_errors:
            errors.append(f"baseline invalid: {error}")
        if baseline_parsed is not None:
            baseline_manifest = baseline_parsed["manifest"]
            baseline_scenarios = dict(baseline_parsed["scenarios"])
            policy_errors: list[str] = []
            policy = _check_policy(baseline_manifest, policy_errors)
            for error in policy_errors:
                errors.append(f"baseline policy invalid: {error}")
            new_runtime = _runtime_environment(environment)
            base_runtime = _runtime_environment(baseline_manifest.get("environment"))
            if base_runtime != new_runtime:
                errors.append("baseline and candidate runtime environments differ")
            candidate_source = (
                manifest.get("source")
                if isinstance(manifest.get("source"), Mapping)
                else {}
            )
            base_source = (
                baseline_manifest.get("source")
                if isinstance(baseline_manifest.get("source"), Mapping)
                else {}
            )
            if candidate_source.get("digest") == base_source.get("digest"):
                errors.append("candidate source digest must differ from pre-change baseline")

    artifacts = _artifact_index(
        manifest,
        manifest_dir,
        environment=environment,
        source=manifest.get("source") if isinstance(manifest.get("source"), Mapping) else None,
        errors=errors,
    )

    candidate_scenarios: dict[str, dict[str, Any]] = {}
    scenarios_raw = manifest.get("scenarios")
    if not isinstance(scenarios_raw, list):
        errors.append("manifest.scenarios must be a list")
    else:
        seen: set[str] = set()
        for index, entry in enumerate(scenarios_raw):
            if not isinstance(entry, Mapping):
                errors.append(f"scenarios[{index}] invalid")
                continue
            scenario_id = entry.get("id")
            path_kind = entry.get("path_kind")
            relative = entry.get("artifact")
            if not isinstance(scenario_id, str) or not isinstance(path_kind, str):
                errors.append(f"scenarios[{index}] id/path_kind invalid")
                continue
            if scenario_id in seen or scenario_id not in REQUIRED_SCENARIOS:
                errors.append(f"scenarios duplicate/unexpected scenario: {scenario_id}")
                continue
            seen.add(scenario_id)
            if path_kind != REQUIRED_SCENARIOS[scenario_id]:
                errors.append(f"scenario {scenario_id} path_kind mismatch")
            document = artifacts.get(str(relative)) if isinstance(relative, str) else None
            if document is None:
                errors.append(f"scenario {scenario_id} artifact missing: {relative}")
                continue
            scenario_errors, _ = BASELINE._check_scenario_artifact(
                document,
                scenario_id=scenario_id,
                path_kind=path_kind,
                manifest=manifest,
                environment=environment,
                min_repeats=int(policy.get("min_repeats", 2)),
            )
            errors.extend(f"scenario {scenario_id}: {error}" for error in scenario_errors)
            if not scenario_errors:
                candidate_scenarios[scenario_id] = document
        for scenario_id in REQUIRED_SCENARIOS:
            if scenario_id not in seen:
                errors.append(f"required scenario missing: {scenario_id}")

    candidate_explains: dict[str, dict[str, Any]] = {}
    explains_raw = manifest.get("explain")
    if not isinstance(explains_raw, list):
        errors.append("manifest.explain must be a list")
    else:
        seen_explains: set[str] = set()
        for index, entry in enumerate(explains_raw):
            if not isinstance(entry, Mapping):
                errors.append(f"explain[{index}] invalid")
                continue
            explain_id = entry.get("id")
            relative = entry.get("artifact")
            if not isinstance(explain_id, str) or not isinstance(relative, str):
                errors.append(f"explain[{index}] id/artifact invalid")
                continue
            if explain_id in seen_explains or explain_id not in REQUIRED_EXPLAINS:
                errors.append(f"explain duplicate/unexpected: {explain_id}")
                continue
            seen_explains.add(explain_id)
            document = artifacts.get(relative)
            if document is None:
                errors.append(f"explain {explain_id} artifact missing: {relative}")
                continue
            explain_errors = BASELINE._check_explain_artifact(
                document,
                explain_id=explain_id,
                manifest=manifest,
                environment=environment,
            )
            errors.extend(f"explain {explain_id}: {error}" for error in explain_errors)
            if not explain_errors:
                candidate_explains[explain_id] = document
        for explain_id in REQUIRED_EXPLAINS:
            if explain_id not in seen_explains:
                errors.append(f"required explain missing: {explain_id}")

    comparisons: dict[str, dict[str, Any]] = {}
    if baseline_scenarios and candidate_scenarios:
        comparisons = _compare_normal_gates(
            baseline_scenarios,
            candidate_scenarios,
            policy=policy,
            errors=errors,
        )

    gates: dict[str, dict[str, Any]] = {}
    gates_raw = manifest.get("gates")
    if not isinstance(gates_raw, list):
        errors.append("manifest.gates must be a list")
    else:
        seen_gates: set[str] = set()
        for index, entry in enumerate(gates_raw):
            if not isinstance(entry, Mapping):
                errors.append(f"gates[{index}] invalid")
                continue
            gate_id = entry.get("id")
            relative = entry.get("artifact")
            if not isinstance(gate_id, str) or not isinstance(relative, str):
                errors.append(f"gates[{index}] id/artifact invalid")
                continue
            if gate_id in seen_gates or gate_id not in GATE_IDS:
                errors.append(f"gates duplicate/unexpected: {gate_id}")
                continue
            seen_gates.add(gate_id)
            document = artifacts.get(relative)
            if document is None:
                errors.append(f"gate {gate_id} artifact missing: {relative}")
                continue
            if document.get("gate_id") != gate_id:
                errors.append(f"gate {gate_id} artifact gate_id mismatch")
                continue
            gates[gate_id] = document
        for gate_id in GATE_IDS:
            if gate_id not in seen_gates:
                errors.append(f"required gate missing: {gate_id}")

    if "normal_agentic_fire_io" in gates:
        _check_gate_normal_io(gates["normal_agentic_fire_io"], comparisons, errors)
    if "skip_zero_console_material" in gates:
        _check_gate_skip(
            gates["skip_zero_console_material"],
            baseline_scenarios,
            candidate_scenarios,
            errors,
            comparison=comparisons.get("skip_quota"),
        )
    if "maintenance_bounded_scans" in gates:
        _check_gate_maintenance(gates["maintenance_bounded_scans"], errors)
    if "claim_query_plan" in gates:
        _check_gate_claim_plan(gates["claim_query_plan"], candidate_explains, errors)
    if "last_fire_query_plan" in gates:
        _check_gate_last_fire(gates["last_fire_query_plan"], candidate_explains, errors)
    if "same_moment_batch_latency" in gates:
        _check_gate_batch_latency(
            gates["same_moment_batch_latency"], comparisons, errors
        )
    if "lease_fencing_recheck" in gates:
        _check_gate_lease(gates["lease_fencing_recheck"], errors)
    if "precheck_race_zero_write" in gates:
        _check_gate_precheck(gates["precheck_race_zero_write"], errors)
    if "multi_slot_fire_execution_conflict" in gates:
        _check_gate_conflict(gates["multi_slot_fire_execution_conflict"], errors)
    if "enumeration_truncation" in gates:
        _check_gate_enumeration(gates["enumeration_truncation"], errors)
    if "draft_read_single_query" in gates:
        _check_gate_draft(gates["draft_read_single_query"], candidate_explains, errors)

    if errors:
        return errors, None
    return [], {
        "manifest": manifest,
        "baseline": baseline_manifest,
        "scenarios": candidate_scenarios,
        "explains": candidate_explains,
        "gates": gates,
        "comparisons": comparisons,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)
    errors, parsed = validate_manifest(args.manifest)
    if errors or parsed is None:
        print(json.dumps({"status": "FAILED", "errors": errors}, ensure_ascii=False))
        return 1
    print(
        json.dumps(
            {
                "status": "PASSED",
                "errors": [],
                "gates": list(GATE_IDS),
                "scenarios": sorted(parsed["scenarios"]),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
