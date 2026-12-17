#!/usr/bin/env python3
"""Verify the real-artifact runtime PG IO performance gate.

This script is intentionally NOT collected by pytest: it validates a manifest that points at
real baseline/candidate profiling artifacts produced by the baseline collector on the same
environment. It fails closed on missing/forged artifacts, environment drift, synthetic samples,
version drift, or any comparator failure.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MANIFEST_VERSION = 1
SOURCE_DIGEST_DIRS = ("apps", "packages", "migrations")
SOURCE_DIGEST_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".sql", ".json", ".toml", ".ini", ".yaml", ".yml"}
)
SOURCE_DIGEST_SKIPPED_PARTS = frozenset({"__pycache__", "node_modules", "dist", ".venv"})
SCENARIO_REQUIREMENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "single_run_195_193": (
        "normal",
        ("status", "wall_sec", "logical_io_bytes", "sql_calls", "transactions"),
    ),
    "capacity_1000x1": (
        "normal",
        (
            "users",
            "admitted",
            "completed",
            "system_error_ratio",
            "admission_p95_ms",
            "first_delta_p95_ms",
            "event_tail_wakeups",
            "background_sql_statements",
            "background_sql_by_stage",
            "events_batched",
            "background_sql_per_success",
            "events_per_success",
            "background_sql_per_event",
            "maintenance_ok_total",
            "maintenance_failed",
            "wakeup_hint_events",
            "runtime_cpu_pct",
            "pytest_exitstatus",
        ),
    ),
    "task_50x50": ("normal", ("models", "tools", "status")),
    "capacity_400_600_800": ("normal", ("profiles", "status")),
    "long_draft": ("normal", ("command_duration_sec", "max_pg_tx_age_sec", "status")),
    "cleanup_50_122_per_sec": ("normal", ("rates", "status")),
    "retained_100k_500k": ("normal", ("levels", "status")),
    "redis_cluster_failover_unavailable": (
        "fault",
        ("failover_safe", "unavailable_fail_closed", "no_manual_reset", "status"),
    ),
    "recovery_10k_100k_500k_leader_switch": (
        "fault",
        ("levels", "leader_switch", "status"),
    ),
    "egress_artifact_registration": (
        "normal",
        ("status", "egress_calls", "artifact_registrations"),
    ),
    "idle_multi_replica": (
        "normal",
        ("status", "runtime_replicas", "idle_pg_queries"),
    ),
    "pg_disconnect_recovery": (
        "fault",
        ("status", "recovered_runs", "no_duplicate_terminal"),
    ),
}
RAW_WRAPPED_SCENARIOS = frozenset(
    {
        "single_run_195_193",
        "capacity_1000x1",
        "capacity_400_600_800",
        "task_50x50",
        "long_draft",
        "egress_artifact_registration",
        "idle_multi_replica",
        "pg_disconnect_recovery",
    }
)
COMPARABLE_NORMAL_SCENARIOS = frozenset(
    {
        "capacity_1000x1",
        "capacity_400_600_800",
        "task_50x50",
        "long_draft",
        "cleanup_50_122_per_sec",
        "retained_100k_500k",
        "egress_artifact_registration",
        "idle_multi_replica",
    }
)


def compute_source_digest(root: Path = REPO_ROOT) -> str:
    digest = hashlib.sha256()
    paths: list[Path] = []
    for base in SOURCE_DIGEST_DIRS:
        directory = root / base
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if not path.is_file() or path.suffix not in SOURCE_DIGEST_SUFFIXES:
                continue
            parts = path.relative_to(root).parts
            if any(part in SOURCE_DIGEST_SKIPPED_PARTS for part in parts):
                continue
            paths.append(path)
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def current_source_metadata(root: Path = REPO_ROOT) -> dict[str, str]:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        revision = completed.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        revision = "unknown"
    return {"revision": revision, "digest": compute_source_digest(root)}
REQUIRED_MANIFEST_KEYS = (
    "manifest_version",
    "scenario",
    "scenario_mode",
    "environment",
    "policy",
    "baseline",
    "candidate",
)


def _load_comparator(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("runtime_pg_io_perf_comparator", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load comparator: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact_entries(raw: Any, *, label: str) -> tuple[list[Mapping[str, Any]], list[str]]:
    if not isinstance(raw, list) or not raw:
        return [], [f"manifest.{label} must be a non-empty list"]
    errors: list[str] = []
    entries: list[Mapping[str, Any]] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            errors.append(f"manifest.{label}[{index}] must be a mapping")
            continue
        if not isinstance(entry.get("path"), str) or not entry["path"].strip():
            errors.append(f"manifest.{label}[{index}].path missing")
            continue
        if not isinstance(entry.get("sha256"), str) or len(entry["sha256"]) != 64:
            errors.append(f"manifest.{label}[{index}].sha256 invalid")
            continue
        if not isinstance(entry.get("bytes"), int) or entry["bytes"] < 0:
            errors.append(f"manifest.{label}[{index}].bytes invalid")
            continue
        entries.append(entry)
    return entries, errors


def _check_artifact_entry(
    entry: Mapping[str, Any], *, label: str, index: int, manifest_dir: Path
) -> tuple[dict[str, Any] | None, list[str]]:
    path = (manifest_dir / str(entry["path"])).resolve()
    if not path.is_file():
        return None, [f"{label}[{index}] missing artifact: {entry['path']}"]
    actual_bytes = path.stat().st_size
    if actual_bytes != int(entry["bytes"]):
        return None, [
            f"{label}[{index}] byte size mismatch: manifest={entry['bytes']} actual={actual_bytes}"
        ]
    actual_hash = _sha256(path)
    if actual_hash != entry["sha256"]:
        return None, [
            f"{label}[{index}] sha256 mismatch: manifest={entry['sha256']} actual={actual_hash}"
        ]
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, [f"{label}[{index}] invalid JSON artifact: {type(exc).__name__}"]
    if not isinstance(document, dict):
        return None, [f"{label}[{index}] artifact root must be a JSON object"]
    return document, []


def _identity_errors(
    document: Mapping[str, Any], *, manifest: Mapping[str, Any], label: str
) -> list[str]:
    errors: list[str] = []
    for key in ("scenario", "scenario_mode"):
        if document.get(key) != manifest.get(key):
            errors.append(
                f"{label} {key} mismatch: manifest={manifest.get(key)!r} artifact={document.get(key)!r}"
            )
    if document.get("environment") != manifest.get("environment"):
        errors.append(f"{label} environment differs from manifest")
    return errors


def _version_errors(document: Mapping[str, Any], *, label: str) -> list[str]:
    env = document.get("environment")
    if not isinstance(env, Mapping):
        return [f"{label} environment missing"]
    errors: list[str] = []
    if not str(env.get("pg_version") or "").startswith("15."):
        errors.append(f"{label} PG version is not 15.x: {env.get('pg_version')!r}")
    if not str(env.get("redis_version") or "").startswith("6.2."):
        errors.append(f"{label} Redis version is not 6.2.x: {env.get('redis_version')!r}")
    if env.get("redis_role") != "master":
        errors.append(f"{label} Redis role must be master: {env.get('redis_role')!r}")
    return errors


def _synthetic_errors(document: Mapping[str, Any], *, label: str) -> list[str]:
    profile = document.get("profile")
    if not isinstance(profile, Mapping):
        return [f"{label} profile missing"]
    notes = str(profile.get("notes") or "").lower()
    if "synthetic" in notes:
        return [f"{label} synthetic profile is not accepted by the real perf gate"]
    return []


def _candidate_evidence_errors(document: Mapping[str, Any], *, label: str) -> list[str]:
    errors: list[str] = []
    evidence = document.get("evidence_metrics")
    if not isinstance(evidence, Mapping) or evidence.get("status") != "available":
        errors.append(f"{label} evidence_metrics must be available in the optimized artifact")
    control = document.get("redis", {}).get("control") if isinstance(document.get("redis"), Mapping) else None
    if not isinstance(control, Mapping) or control.get("status") != "available":
        errors.append(f"{label} redis.control must be available in the optimized artifact")
    else:
        scripts = control.get("scripts")
        if not isinstance(scripts, Mapping) or not {"reserve", "renew", "settle"} <= set(scripts):
            errors.append(f"{label} redis.control.scripts must cover reserve/renew/settle")
    return errors


def _source_binding_errors(
    document: Mapping[str, Any], *, label: str, current_source: Mapping[str, str]
) -> list[str]:
    source = document.get("source")
    if not isinstance(source, Mapping):
        return [f"{label} missing source revision/digest binding"]
    errors: list[str] = []
    if not isinstance(source.get("revision"), str) or not source["revision"].strip():
        errors.append(f"{label} source.revision missing")
    if source.get("digest") != current_source["digest"]:
        errors.append(
            f"{label} source digest mismatch: candidate={source.get('digest')!r} "
            f"current={current_source['digest']!r}"
        )
    return errors


def _baseline_source_binding_errors(
    document: Mapping[str, Any], *, label: str, current_source: Mapping[str, str]
) -> list[str]:
    source = document.get("source")
    if not isinstance(source, Mapping):
        return [f"{label} missing source revision/digest binding"]
    errors: list[str] = []
    if not isinstance(source.get("revision"), str) or not source["revision"].strip():
        errors.append(f"{label} source.revision missing")
    if not isinstance(source.get("digest"), str) or not source["digest"].strip():
        errors.append(f"{label} source.digest missing")
    elif source.get("digest") == current_source.get("digest"):
        errors.append(
            f"{label} uses the current candidate source digest (not a pre-change baseline)"
        )
    return errors


CAPACITY_PROFILES = ("400", "600", "800")


def _capacity_raw_computed(smoke: Mapping[str, Any]) -> dict[str, Any]:
    users = int(smoke["users"])
    admitted = int(smoke["admitted"])
    completed = int(smoke["completed"])
    wall = float(smoke["wall_seconds"])
    runtime = smoke["unit_metrics"]["agent-runtime"]
    background_by_stage: dict[str, float] = {}
    for key, value in runtime.items():
        if not key.startswith("db_statements_total") or 'stage="bg:' not in key:
            continue
        stage = key.split('stage="', 1)[1].split('"', 1)[0]
        background_by_stage[stage] = float(value)
    events_batched = float(runtime.get("event_batch_events_total", 0.0))
    maintenance_ok = sum(
        float(value)
        for key, value in runtime.items()
        if key.startswith("runtime_maintenance_total") and 'status="ok"' in key
    )
    maintenance_failed = sum(
        float(value)
        for key, value in runtime.items()
        if key.startswith("runtime_maintenance_total") and 'status="failed"' in key
    )
    hint_events: dict[str, float] = {}
    for key, value in runtime.items():
        if not key.startswith("runtime_wakeup_hint_total{") or float(value) == 0:
            continue
        topic = key.split('topic="', 1)[1].split('"', 1)[0]
        event = key.split('event="', 1)[1].split('"', 1)[0]
        hint_events[f"{topic}:{event}"] = float(value)
    model_control_failed = float(
        runtime.get('runtime_maintenance_total{loop="model_control",status="failed"}', 0.0)
    )
    pg = smoke.get("postgres") or {}
    wal_per_success = (
        round(float(pg.get("wal_bytes_per_sec", 0.0)) * wall / completed, 1)
        if completed > 0
        else None
    )
    commits_per_success = (
        round(float(pg.get("commits_per_sec", 0.0)) * wall / completed, 3)
        if completed > 0
        else None
    )
    exitstatus = int(smoke["pytest_exitstatus"])
    passed = (
        exitstatus == 0
        and completed == users
        and admitted == users
        and maintenance_failed == 0
        and model_control_failed == 0
    )
    background_sql = sum(background_by_stage.values())
    return {
        "status": "passed" if passed else "failed",
        "pytest_exitstatus": exitstatus,
        "users": users,
        "admitted": admitted,
        "completed": completed,
        "system_error_ratio": smoke["system_error_ratio"],
        "admission_p95_ms": smoke["admission_ms"]["p95"],
        "first_delta_p95_ms": smoke["first_delta_ms"]["p95"],
        "wall_seconds": smoke["wall_seconds"],
        "event_tail_wakeups": float(runtime.get('event_tail_hub_total{outcome="wakeup"}', 0.0)),
        "event_tail_fallback_polls": float(
            runtime.get('event_tail_hub_total{outcome="fallback_poll"}', 0.0)
        ),
        "background_sql_statements": background_sql,
        "background_sql_by_stage": background_by_stage,
        "events_batched": events_batched,
        "maintenance_ok_total": maintenance_ok,
        "maintenance_failed": maintenance_failed,
        "wakeup_hint_events": hint_events,
        "background_sql_per_success": (
            round(background_sql / completed, 3) if completed > 0 else None
        ),
        "events_per_success": (
            round(events_batched / completed, 3) if completed > 0 else None
        ),
        "background_sql_per_event": (
            round(background_sql / events_batched, 3) if events_batched > 0 else None
        ),
        "model_control_failed_ticks": model_control_failed,
        "pg_wal_bytes_per_success": wal_per_success,
        "pg_commits_per_success": commits_per_success,
    }


def _values_close(actual: Any, expected: Any) -> bool:
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and set(actual) == set(expected) and all(
            _values_close(actual[key], expected[key]) for key in expected
        )
    if isinstance(expected, bool) or isinstance(actual, bool):
        return actual is expected
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return math.isclose(float(actual), float(expected), rel_tol=1e-9, abs_tol=1e-6)
    return actual == expected


def _median_value(values: Sequence[Any]) -> Any:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    left, right = ordered[middle - 1], ordered[middle]
    total = left + right
    if isinstance(left, int) and isinstance(right, int) and total % 2 == 0:
        return total // 2
    return total / 2


def _median_dicts(dicts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    keys: set[str] = set()
    for item in dicts:
        keys.update(item)
    if not keys:
        return {}
    return {
        key: _median_value([float(item.get(key, 0.0)) for item in dicts])
        for key in sorted(keys)
    }


def _median_capacity_summary(summaries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if len(summaries) == 1:
        return summaries[0]
    keys: set[str] = set()
    for item in summaries:
        keys.update(item)
    result: dict[str, Any] = {}
    for key in sorted(keys):
        values = [item.get(key) for item in summaries]
        if key in ("background_sql_by_stage", "wakeup_hint_events"):
            result[key] = _median_dicts([item or {} for item in values])
        elif key == "status":
            result[key] = "passed" if all(value == "passed" for value in values) else "failed"
        elif key == "pytest_exitstatus":
            result[key] = 0 if all(value == 0 for value in values) else 1
        elif all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            result[key] = _median_value(values)
        elif all(value == values[0] for value in values):
            result[key] = values[0]
        else:
            raise ValueError(f"capacity repeat field has incompatible values: {key}")
    result["repeats"] = len(summaries)
    result["run_pytest_exitstatuses"] = [item.get("pytest_exitstatus") for item in summaries]
    return result


def _parse_cpu_summary(path: Path) -> dict[str, Any]:
    pattern = re.compile(
        r"^\d+\s+(runtime|worker|gateway|console)\s+([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%\s+(\d+)$"
    )
    runtime: list[dict[str, float]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line.strip())
        if match and match.group(1) == "runtime":
            runtime.append(
                {
                    "max": float(match.group(2)),
                    "p90": float(match.group(3)),
                    "mean": float(match.group(4)),
                    "samples": float(match.group(5)),
                }
            )
    if not runtime:
        raise ValueError("no runtime CPU samples")
    mean = sum(item["mean"] for item in runtime) / len(runtime)
    return {
        "runtime_cpu_pct": round(mean, 1),
        "runtime_cpu_by_process_pct": {
            "processes": len(runtime),
            "mean_across_processes": round(mean, 1),
            "max_process_mean": round(max(item["mean"] for item in runtime), 1),
            "max_sample": round(max(item["max"] for item in runtime), 1),
        },
    }


def _check_file_artifact_entry(
    entry: Mapping[str, Any], *, label: str, manifest_dir: Path
) -> tuple[Path | None, list[str]]:
    if not isinstance(entry, Mapping):
        return None, [f"{label} entry missing"]
    path = (manifest_dir / str(entry.get("path") or "")).resolve()
    if not path.is_file():
        return None, [f"{label} missing artifact: {entry.get('path')}"]
    actual_bytes = path.stat().st_size
    if actual_bytes != int(entry.get("bytes", -1)):
        return None, [
            f"{label} byte size mismatch: manifest={entry.get('bytes')} actual={actual_bytes}"
        ]
    if _sha256(path) != entry.get("sha256"):
        return None, [f"{label} sha256 mismatch"]
    return path, []


def _capacity_raw_profile_errors(
    *,
    label: str,
    raw_doc: Mapping[str, Any],
    prefix: str,
    current_source: Mapping[str, str],
    manifest_environment: Mapping[str, Any],
    baseline: bool,
) -> tuple[list[str], dict[str, Any] | None]:
    errors: list[str] = []
    if baseline:
        errors.extend(
            _baseline_source_binding_errors(
                raw_doc, label=prefix, current_source=current_source
            )
        )
    else:
        errors.extend(
            _source_binding_errors(
                raw_doc, label=prefix, current_source=current_source
            )
        )
    if raw_doc.get("environment") != manifest_environment:
        errors.append(f"{prefix} environment differs from manifest")
    try:
        users_ok = int(raw_doc.get("users", -1)) == int(label)
    except (TypeError, ValueError):
        users_ok = False
    if not users_ok:
        errors.append(f"{prefix} users mismatch: {raw_doc.get('users')!r}")
    if raw_doc.get("pytest_exitstatus") != 0:
        errors.append(
            f"{prefix} pytest_exitstatus must be 0: {raw_doc.get('pytest_exitstatus')!r}"
        )
    try:
        computed = _capacity_raw_computed(raw_doc)
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"{prefix} invalid capacity raw: {type(exc).__name__}")
        return errors, None
    return errors, computed


def _capacity_summary_errors(
    *, prefix: str, profile: Any, expected: Mapping[str, Any]
) -> list[str]:
    if not isinstance(profile, Mapping):
        return [f"{prefix} summary profile missing"]
    return [
        f"{prefix} raw recomputed mismatch: {field}"
        for field in expected
        if not _values_close(profile.get(field), expected[field])
    ]


def _capacity_raw_profiles_errors(
    document: Mapping[str, Any],
    *,
    prefix: str,
    manifest_dir: Path,
    current_source: Mapping[str, str],
    manifest_environment: Mapping[str, Any],
    baseline: bool,
) -> list[str]:
    mapping = document.get("raw_artifacts")
    if not isinstance(mapping, Mapping) or set(mapping) != set(CAPACITY_PROFILES):
        detail = sorted(mapping) if isinstance(mapping, Mapping) else type(mapping).__name__
        return [f"{prefix} raw_artifacts must map exactly 400/600/800: {detail}"]
    errors: list[str] = []
    summary = document.get("summary")
    profiles = summary.get("profiles") if isinstance(summary, Mapping) else None
    if not isinstance(profiles, Mapping) or set(profiles) != set(CAPACITY_PROFILES):
        errors.append(f"{prefix} summary profiles must be exactly 400/600/800")
        return errors
    for label in CAPACITY_PROFILES:
        entry_value = mapping.get(label)
        if label == "600":
            if not isinstance(entry_value, list) or len(entry_value) < 3:
                errors.append(f"{prefix} raw[600] requires at least three repeat artifacts")
                continue
            entries = entry_value
            digests = [
                entry.get("sha256") for entry in entries if isinstance(entry, Mapping)
            ]
            if len(digests) != len(entries) or len(set(digests)) != len(entries):
                errors.append(f"{prefix} duplicate capacity repeat artifacts")
                continue
        else:
            if not isinstance(entry_value, Mapping):
                errors.append(f"{prefix} raw[{label}] artifact entry missing")
                continue
            entries = [entry_value]
        computed_list: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            raw_doc, raw_errors = _check_artifact_entry(
                entry,
                label=f"{prefix} raw[{label}][{index}]",
                index=0,
                manifest_dir=manifest_dir,
            )
            errors.extend(raw_errors)
            if raw_doc is None:
                continue
            raw_source = raw_doc.get("source")
            wrapper_source = document.get("source")
            if isinstance(raw_source, Mapping) and isinstance(wrapper_source, Mapping):
                if wrapper_source.get("digest") != raw_source.get("digest"):
                    errors.append(
                        f"{prefix} raw[{label}][{index}] source digest differs from wrapper"
                    )
            per_errors, computed = _capacity_raw_profile_errors(
                label=label,
                raw_doc=raw_doc,
                prefix=f"{prefix} raw[{label}][{index}]",
                current_source=current_source,
                manifest_environment=manifest_environment,
                baseline=baseline,
            )
            errors.extend(per_errors)
            if computed is not None:
                computed_list.append(computed)
        if len(computed_list) != len(entries):
            continue
        try:
            expected = _median_capacity_summary(computed_list)
        except (TypeError, ValueError) as exc:
            errors.append(f"{prefix} raw[{label}] median failed: {type(exc).__name__}")
            continue
        errors.extend(
            _capacity_summary_errors(
                prefix=f"{prefix} raw[{label}]",
                profile=profiles.get(label),
                expected=expected,
            )
        )
    if not errors and not baseline:
        if not isinstance(summary, Mapping) or summary.get("status") != "passed":
            errors.append(f"{prefix} capacity wrapper status is not passed")
    return errors


def _capacity_1000_artifact_errors(
    document: Mapping[str, Any],
    *,
    prefix: str,
    manifest_dir: Path,
    current_source: Mapping[str, str],
    manifest_environment: Mapping[str, Any],
    baseline: bool,
) -> list[str]:
    raw = document.get("raw_artifact")
    if not isinstance(raw, Mapping):
        return [f"{prefix} raw_artifact missing for wrapper document"]
    raw_doc, errors = _check_artifact_entry(
        raw, label=f"{prefix} raw", index=0, manifest_dir=manifest_dir
    )
    errors = list(errors)
    if raw_doc is None:
        return errors
    per_errors, computed = _capacity_raw_profile_errors(
        label="1000",
        raw_doc=raw_doc,
        prefix=f"{prefix} raw",
        current_source=current_source,
        manifest_environment=manifest_environment,
        baseline=baseline,
    )
    errors.extend(per_errors)
    raw_source = raw_doc.get("source")
    wrapper_source = document.get("source")
    if isinstance(raw_source, Mapping) and isinstance(wrapper_source, Mapping):
        if wrapper_source.get("digest") != raw_source.get("digest"):
            errors.append(f"{prefix} wrapper source digest differs from raw artifact")
    if computed is not None:
        summary = document.get("summary")
        errors.extend(
            _capacity_summary_errors(
                prefix=f"{prefix} raw", profile=summary, expected=computed
            )
        )
    cpu_entry = document.get("cpu_artifact")
    if not isinstance(cpu_entry, Mapping):
        errors.append(f"{prefix} cpu_artifact missing for wrapper document")
    else:
        cpu_path, cpu_errors = _check_file_artifact_entry(
            cpu_entry, label=f"{prefix} cpu", manifest_dir=manifest_dir
        )
        errors.extend(cpu_errors)
        if cpu_path is not None:
            try:
                cpu_summary = _parse_cpu_summary(cpu_path)
            except (OSError, ValueError) as exc:
                errors.append(f"{prefix} cpu artifact invalid: {type(exc).__name__}")
            else:
                summary = document.get("summary")
                if not isinstance(summary, Mapping):
                    errors.append(f"{prefix} summary missing")
                else:
                    for field, value in cpu_summary.items():
                        if not _values_close(summary.get(field), value):
                            errors.append(
                                f"{prefix} cpu recomputed mismatch: {field}"
                            )
    return errors


def _raw_provenance_errors(
    document: Mapping[str, Any],
    *,
    prefix: str,
    manifest_dir: Path,
    current_source: Mapping[str, str],
    manifest_environment: Mapping[str, Any],
) -> list[str]:
    if document.get("scenario") == "capacity_400_600_800":
        return _capacity_raw_profiles_errors(
            document,
            prefix=prefix,
            manifest_dir=manifest_dir,
            current_source=current_source,
            manifest_environment=manifest_environment,
            baseline=False,
        )
    if document.get("scenario") == "capacity_1000x1":
        return _capacity_1000_artifact_errors(
            document,
            prefix=prefix,
            manifest_dir=manifest_dir,
            current_source=current_source,
            manifest_environment=manifest_environment,
            baseline=False,
        )
    raw = document.get("raw_artifact")
    if raw is None:
        if document.get("scenario") in RAW_WRAPPED_SCENARIOS:
            return [f"{prefix} raw_artifact missing for wrapper document"]
        return []
    errors: list[str] = []
    raw_doc, raw_errors = _check_artifact_entry(
        raw, label=f"{prefix} raw", index=0, manifest_dir=manifest_dir
    )
    errors.extend(raw_errors)
    if raw_doc is None:
        return errors
    errors.extend(
        _source_binding_errors(raw_doc, label=f"{prefix} raw", current_source=current_source)
    )
    if raw_doc.get("environment") != manifest_environment:
        errors.append(f"{prefix} raw environment differs from manifest")
    document_source = document.get("source")
    if isinstance(document_source, Mapping) and isinstance(raw_doc.get("source"), Mapping):
        if document_source.get("digest") != raw_doc["source"].get("digest"):
            errors.append(f"{prefix} wrapper source digest differs from raw artifact")
    return errors


def _compare_number(
    errors: list[str],
    *,
    label: str,
    baseline: Any,
    candidate: Any,
    higher_is_better: bool,
    tolerance: float,
) -> None:
    if not isinstance(baseline, (int, float)) or isinstance(baseline, bool):
        errors.append(f"{label} baseline value invalid: {baseline!r}")
        return
    if not isinstance(candidate, (int, float)) or isinstance(candidate, bool):
        errors.append(f"{label} candidate value invalid: {candidate!r}")
        return
    if higher_is_better:
        threshold = float(baseline) * (1.0 - tolerance)
        if float(candidate) + 1e-9 < threshold:
            errors.append(
                f"{label} regressed: baseline={baseline} candidate={candidate} "
                f"threshold={threshold:.4f}"
            )
    else:
        threshold = float(baseline) * (1.0 + tolerance)
        if float(candidate) - 1e-9 > threshold:
            errors.append(
                f"{label} regressed: baseline={baseline} candidate={candidate} "
                f"threshold={threshold:.4f}"
            )


def _compare_required_reduction(
    errors: list[str],
    *,
    label: str,
    baseline: Any,
    candidate: Any,
    min_reduction: float,
) -> None:
    if not isinstance(baseline, (int, float)) or isinstance(baseline, bool):
        errors.append(f"{label} baseline value invalid: {baseline!r}")
        return
    if not isinstance(candidate, (int, float)) or isinstance(candidate, bool):
        errors.append(f"{label} candidate value invalid: {candidate!r}")
        return
    threshold = float(baseline) * (1.0 - min_reduction)
    if float(candidate) - 1e-9 > threshold:
        errors.append(
            f"{label} reduction below {min_reduction:.2%}: "
            f"baseline={baseline} candidate={candidate} threshold={threshold:.4f}"
        )


def _capacity_compare_errors(
    *,
    label: str,
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    latency_tol = float(policy.get("latency_tolerance_fraction", 0.0))
    throughput_tol = float(policy.get("throughput_tolerance_fraction", 0.0))
    users = candidate.get("users")
    base_users = baseline.get("users")
    if not isinstance(users, (int, float)) or users <= 0:
        errors.append(f"{label} candidate users invalid")
        return errors
    if not isinstance(base_users, (int, float)) or base_users <= 0:
        errors.append(f"{label} baseline users invalid")
        return errors
    base_success = float(baseline.get("completed", 0)) / float(base_users)
    cand_success = float(candidate.get("completed", 0)) / float(users)
    if cand_success + 1e-9 < base_success:
        errors.append(
            f"{label} success ratio regressed: baseline={base_success:.4f} candidate={cand_success:.4f}"
        )
    if float(candidate.get("system_error_ratio", 1.0)) > float(
        baseline.get("system_error_ratio", 0.0)
    ) + 1e-9:
        errors.append(f"{label} system_error_ratio regressed")
    base_wall = baseline.get("wall_seconds")
    cand_wall = candidate.get("wall_seconds")
    if (
        isinstance(base_wall, (int, float))
        and base_wall > 0
        and isinstance(cand_wall, (int, float))
        and cand_wall > 0
    ):
        _compare_number(
            errors,
            label=f"{label} throughput",
            baseline=float(baseline["completed"]) / float(base_wall),
            candidate=float(candidate["completed"]) / float(cand_wall),
            higher_is_better=True,
            tolerance=throughput_tol,
        )
    for field in ("admission_p95_ms", "first_delta_p95_ms"):
        _compare_number(
            errors,
            label=f"{label} {field}",
            baseline=baseline.get(field),
            candidate=candidate.get(field),
            higher_is_better=False,
            tolerance=latency_tol,
        )
    for field in ("pg_wal_bytes_per_success", "pg_commits_per_success"):
        if baseline.get(field) is not None and candidate.get(field) is not None:
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline.get(field),
                candidate=candidate.get(field),
                higher_is_better=False,
                tolerance=0.0,
            )
    for field, tolerance in (
        ("background_sql_per_success", latency_tol),
        ("background_sql_per_event", latency_tol),
    ):
        if field in baseline or field in candidate:
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline.get(field),
                candidate=candidate.get(field),
                higher_is_better=False,
                tolerance=tolerance,
            )
    for role, summary in (("baseline", baseline), ("candidate", candidate)):
        if summary.get("pytest_exitstatus") != 0:
            errors.append(
                f"{label} {role} pytest_exitstatus must be 0: {summary.get('pytest_exitstatus')!r}"
            )
    if candidate.get("maintenance_failed") not in (0, 0.0):
        errors.append(f"{label} candidate maintenance_failed non-zero")
    if candidate.get("model_control_failed_ticks") not in (0, 0.0):
        errors.append(f"{label} candidate model_control_failed_ticks non-zero")
    errors.extend(
        _capacity_background_errors(
            label=label, baseline=baseline, candidate=candidate, policy=policy
        )
    )
    return errors


def _capacity_background_errors(
    *,
    label: str,
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    latency_tol = float(policy.get("latency_tolerance_fraction", 0.0))
    base_events = baseline.get("events_batched")
    cand_events = candidate.get("events_batched")
    if (
        not isinstance(base_events, (int, float))
        or base_events <= 0
        or not isinstance(cand_events, (int, float))
        or cand_events <= 0
    ):
        errors.append(f"{label} events_batched invalid")
        return errors
    base_stage = baseline.get("background_sql_by_stage")
    cand_stage = candidate.get("background_sql_by_stage")
    if not isinstance(base_stage, Mapping) or not isinstance(cand_stage, Mapping):
        errors.append(f"{label} background_sql_by_stage missing")
    elif set(base_stage) != set(cand_stage):
        errors.append(f"{label} background_sql_by_stage sets differ")
    else:
        base_wakeups = baseline.get("event_tail_wakeups")
        cand_wakeups = candidate.get("event_tail_wakeups")
        for stage in sorted(base_stage):
            base_value = base_stage[stage]
            cand_value = cand_stage[stage]
            if not isinstance(base_value, (int, float)) or not isinstance(cand_value, (int, float)):
                errors.append(f"{label} background stage {stage} invalid")
                continue
            if (
                stage == "bg:tail"
                and isinstance(base_wakeups, (int, float))
                and base_wakeups > 0
                and isinstance(cand_wakeups, (int, float))
                and cand_wakeups > 0
            ):
                base_norm = float(base_value) / float(base_wakeups)
                cand_norm = float(cand_value) / float(cand_wakeups)
                name = "bg_tail_sql_per_wakeup"
            else:
                base_norm = float(base_value) / float(base_events)
                cand_norm = float(cand_value) / float(cand_events)
                name = f"{stage}_per_event"
            _compare_number(
                errors,
                label=f"{label} {name}",
                baseline=base_norm,
                candidate=cand_norm,
                higher_is_better=False,
                tolerance=latency_tol,
            )
        _compare_number(
            errors,
            label=f"{label} background_sql_per_event",
            baseline=float(baseline.get("background_sql_statements", 0.0)) / float(base_events),
            candidate=float(candidate.get("background_sql_statements", 0.0)) / float(cand_events),
            higher_is_better=False,
            tolerance=latency_tol,
        )
    for field in ("maintenance_ok_total",):
        if baseline.get(field) is not None or candidate.get(field) is not None:
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline.get(field),
                candidate=candidate.get(field),
                higher_is_better=False,
                tolerance=latency_tol,
            )
    if candidate.get("runtime_cpu_pct") is not None:
        if baseline.get("runtime_cpu_pct") is None:
            errors.append(f"{label} baseline runtime_cpu_pct missing")
        else:
            _compare_number(
                errors,
                label=f"{label} runtime_cpu_pct",
                baseline=baseline.get("runtime_cpu_pct"),
                candidate=candidate.get("runtime_cpu_pct"),
                higher_is_better=False,
                tolerance=latency_tol,
            )
    hint_events = candidate.get("wakeup_hint_events")
    if not isinstance(hint_events, Mapping) or not hint_events:
        errors.append(f"{label} candidate wakeup_hint_events missing/empty")
    return errors


def _scenario_compare_errors(
    *,
    scenario: str,
    baseline_summary: Mapping[str, Any],
    candidate_summary: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> list[str]:
    label = f"scenario[{scenario}]"
    latent_tol = float(policy.get("latency_tolerance_fraction", 0.0))
    throughput_tol = float(policy.get("throughput_tolerance_fraction", 0.0))
    io_tol = float(policy.get("min_io_reduction_fraction", 0.0))
    errors: list[str] = []
    if scenario == "capacity_1000x1":
        return _capacity_compare_errors(
            label=label,
            baseline=baseline_summary,
            candidate=candidate_summary,
            policy=policy,
        )
    if scenario == "capacity_400_600_800":
        base_profiles = baseline_summary.get("profiles")
        cand_profiles = candidate_summary.get("profiles")
        if not isinstance(base_profiles, Mapping) or not isinstance(cand_profiles, Mapping):
            return [f"{label} profiles missing"]
        if set(base_profiles) != set(cand_profiles):
            errors.append(f"{label} profile set differs: {set(base_profiles)} vs {set(cand_profiles)}")
            return errors
        if set(base_profiles) != set(CAPACITY_PROFILES):
            errors.append(
                f"{label} profile set must be exactly 400/600/800: {sorted(base_profiles)}"
            )
            return errors
        for name in sorted(base_profiles):
            errors.extend(
                _capacity_compare_errors(
                    label=f"{label}.{name}",
                    baseline=base_profiles[name],
                    candidate=cand_profiles[name],
                    policy=policy,
                )
            )
        return errors
    if scenario == "task_50x50":
        _compare_required_reduction(
            errors,
            label=f"{label} logical_io_bytes",
            baseline=baseline_summary.get("logical_io_bytes"),
            candidate=candidate_summary.get("logical_io_bytes"),
            min_reduction=io_tol,
        )
        for field in ("sql_calls", "transactions"):
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline_summary.get(field),
                candidate=candidate_summary.get(field),
                higher_is_better=False,
                tolerance=0.0,
            )
        _compare_number(
            errors,
            label=f"{label} wall_sec",
            baseline=baseline_summary.get("wall_sec"),
            candidate=candidate_summary.get("wall_sec"),
            higher_is_better=False,
            tolerance=latent_tol,
        )
        return errors
    if scenario == "long_draft":
        _compare_number(
            errors,
            label=f"{label} max_pg_tx_age_sec",
            baseline=baseline_summary.get("max_pg_tx_age_sec"),
            candidate=candidate_summary.get("max_pg_tx_age_sec"),
            higher_is_better=False,
            tolerance=latent_tol,
        )
        return errors
    if scenario == "cleanup_50_122_per_sec":
        base_rates = baseline_summary.get("rates")
        cand_rates = candidate_summary.get("rates")
        if not isinstance(base_rates, Mapping) or not isinstance(cand_rates, Mapping):
            return [f"{label} rates missing"]
        if set(base_rates) != set(cand_rates):
            return [f"{label} rate set differs"]
        for rate in sorted(base_rates):
            base_rate = base_rates[rate]
            cand_rate = cand_rates[rate]
            if not cand_rate.get("backlog_converged"):
                errors.append(f"{label}.{rate} backlog did not converge")
            _compare_number(
                errors,
                label=f"{label}.{rate} throughput_per_sec",
                baseline=base_rate.get("throughput_per_sec"),
                candidate=cand_rate.get("throughput_per_sec"),
                higher_is_better=True,
                tolerance=throughput_tol,
            )
            base_converged = bool(base_rate.get("backlog_converged"))
            candidate_converged = bool(cand_rate.get("backlog_converged"))
            if not base_converged and candidate_converged:
                # Baseline could not drain the same arrival rate; compare work-normalized
                # WAL instead of total WAL/latency (baseline did far less cleanup work).
                base_rows = base_rate.get("cleaned_total")
                cand_rows = cand_rate.get("cleaned_total")
                base_wal = base_rate.get("pg_wal_bytes")
                cand_wal = cand_rate.get("pg_wal_bytes")
                if (
                    isinstance(base_rows, (int, float))
                    and isinstance(cand_rows, (int, float))
                    and base_rows > 0
                    and cand_rows > 0
                    and isinstance(base_wal, (int, float))
                    and isinstance(cand_wal, (int, float))
                ):
                    _compare_number(
                        errors,
                        label=f"{label}.{rate} pg_wal_bytes_per_cleaned",
                        baseline=float(base_wal) / float(base_rows),
                        candidate=float(cand_wal) / float(cand_rows),
                        higher_is_better=False,
                        tolerance=0.0,
                    )
                continue
            for field in ("sweep_ms_p95", "sweep_ms_p99"):
                _compare_number(
                    errors,
                    label=f"{label}.{rate} {field}",
                    baseline=base_rate.get(field),
                    candidate=cand_rate.get(field),
                    higher_is_better=False,
                    tolerance=latent_tol,
                )
            if base_rate.get("pg_wal_bytes") is not None:
                _compare_number(
                    errors,
                    label=f"{label}.{rate} pg_wal_bytes",
                    baseline=base_rate.get("pg_wal_bytes"),
                    candidate=cand_rate.get("pg_wal_bytes"),
                    higher_is_better=False,
                    tolerance=0.0,
                )
        return errors
    if scenario == "egress_artifact_registration":
        _compare_required_reduction(
            errors,
            label=f"{label} logical_io_bytes",
            baseline=baseline_summary.get("logical_io_bytes"),
            candidate=candidate_summary.get("logical_io_bytes"),
            min_reduction=io_tol,
        )
        for field in ("sql_calls", "transactions"):
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline_summary.get(field),
                candidate=candidate_summary.get(field),
                higher_is_better=False,
                tolerance=0.0,
            )
        _compare_number(
            errors,
            label=f"{label} wall_sec",
            baseline=baseline_summary.get("wall_sec"),
            candidate=candidate_summary.get("wall_sec"),
            higher_is_better=False,
            tolerance=latent_tol,
        )
        for field in ("egress_calls", "artifact_registrations"):
            base_value = baseline_summary.get(field)
            cand_value = candidate_summary.get(field)
            if not isinstance(base_value, (int, float)) or not isinstance(cand_value, (int, float)):
                errors.append(f"{label} {field} invalid")
            elif cand_value < base_value:
                errors.append(
                    f"{label} {field} reduced: baseline={base_value} candidate={cand_value}"
                )
        return errors
    if scenario == "idle_multi_replica":
        if candidate_summary.get("evidence_queries") not in (0, 0.0):
            errors.append(
                f"{label} idle evidence queries must be 0: got {candidate_summary.get('evidence_queries')!r}"
            )
        if baseline_summary.get("runtime_replicas") != candidate_summary.get("runtime_replicas"):
            errors.append(f"{label} runtime_replicas differ")
        for field in ("idle_pg_queries", "idle_commits"):
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline_summary.get(field),
                candidate=candidate_summary.get(field),
                higher_is_better=False,
                tolerance=latent_tol,
            )
        return errors
    if scenario == "retained_100k_500k":
        base_levels = baseline_summary.get("levels")
        cand_levels = candidate_summary.get("levels")
        if not isinstance(base_levels, Mapping) or not isinstance(cand_levels, Mapping):
            return [f"{label} levels missing"]
        if set(base_levels) != set(cand_levels):
            return [f"{label} level set differs"]
        for level in sorted(base_levels):
            _compare_number(
                errors,
                label=f"{label}.{level} recovery_sec",
                baseline=base_levels[level].get("recovery_sec"),
                candidate=cand_levels[level].get("recovery_sec"),
                higher_is_better=False,
                tolerance=latent_tol,
            )
        return errors
    # Other scenario-specific summaries must at least provide comparable numeric fields.
    for field in ("throughput", "latency_ms", "pg_io_bytes"):
        if field in baseline_summary and field in candidate_summary:
            _compare_number(
                errors,
                label=f"{label} {field}",
                baseline=baseline_summary[field],
                candidate=candidate_summary[field],
                higher_is_better=field == "throughput",
                tolerance=latent_tol if field != "throughput" else throughput_tol,
            )
    return errors


def _scenario_baseline_errors(
    *,
    scenario: str,
    entry: Mapping[str, Any],
    candidate_summary: Mapping[str, Any],
    manifest_dir: Path,
    manifest_environment: Mapping[str, Any],
    policy: Mapping[str, Any],
    candidate_source: Mapping[str, str],
) -> list[str]:
    baseline = entry.get("baseline")
    if not isinstance(baseline, Mapping):
        return [f"scenario[{scenario}] unverified: missing comparable baseline artifact"]
    label = f"scenario[{scenario}] baseline"
    checked, errors = _check_artifact_entry(
        baseline, label=label, index=0, manifest_dir=manifest_dir
    )
    if checked is None:
        return errors
    errors.extend(
        _baseline_source_binding_errors(
            checked, label=label, current_source=candidate_source
        )
    )
    if scenario in RAW_WRAPPED_SCENARIOS:
        if scenario == "capacity_400_600_800":
            errors.extend(
                _capacity_raw_profiles_errors(
                    checked,
                    prefix=label,
                    manifest_dir=manifest_dir,
                    current_source=candidate_source,
                    manifest_environment=manifest_environment,
                    baseline=True,
                )
            )
        elif scenario == "capacity_1000x1":
            errors.extend(
                _capacity_1000_artifact_errors(
                    checked,
                    prefix=label,
                    manifest_dir=manifest_dir,
                    current_source=candidate_source,
                    manifest_environment=manifest_environment,
                    baseline=True,
                )
            )
        else:
            raw = checked.get("raw_artifact")
            if not isinstance(raw, Mapping):
                errors.append(f"{label} raw_artifact missing for comparable wrapper")
            else:
                raw_doc, raw_errors = _check_artifact_entry(
                    raw, label=f"{label} raw", index=0, manifest_dir=manifest_dir
                )
                errors.extend(raw_errors)
                if raw_doc is not None:
                    errors.extend(
                        _baseline_source_binding_errors(
                            raw_doc,
                            label=f"{label} raw",
                            current_source=candidate_source,
                        )
                    )
                    if raw_doc.get("environment") != manifest_environment:
                        errors.append(f"{label} raw environment differs from manifest")
                    wrapper_source = checked.get("source")
                    raw_source = raw_doc.get("source")
                    if isinstance(wrapper_source, Mapping) and isinstance(raw_source, Mapping):
                        if wrapper_source.get("digest") != raw_source.get("digest"):
                            errors.append(f"{label} wrapper source digest differs from raw artifact")
    if checked.get("scenario") not in (None, scenario):
        errors.append(f"{label} scenario mismatch: {checked.get('scenario')!r}")
    if checked.get("environment") != manifest_environment:
        errors.append(f"{label} environment differs from manifest")
    summary = checked.get("summary")
    if not isinstance(summary, Mapping):
        errors.append(f"{label} summary missing")
        return errors
    errors.extend(
        _scenario_compare_errors(
            scenario=scenario,
            baseline_summary=summary,
            candidate_summary=candidate_summary,
            policy=policy,
        )
    )
    return errors


def _scenario_artifact_errors(
    entry: Any,
    *,
    scenario: str,
    expected_mode: str,
    required_fields: Sequence[str],
    manifest_dir: Path,
    manifest_environment: Mapping[str, Any],
    current_source: Mapping[str, str],
    policy: Mapping[str, Any],
) -> tuple[list[str], dict[str, Any] | None]:
    prefix = f"scenario[{scenario}]"
    if not isinstance(entry, Mapping):
        return [f"{prefix} coverage entry must be a mapping"], None
    errors: list[str] = []
    if entry.get("mode") != expected_mode:
        errors.append(
            f"{prefix} mode must be {expected_mode}: got {entry.get('mode')!r}"
        )
    if entry.get("status") != "passed":
        errors.append(f"{prefix} status must be passed: got {entry.get('status')!r}")
    artifact = entry.get("artifact")
    if not isinstance(artifact, Mapping):
        return errors + [f"{prefix} artifact entry missing"], None
    checked, artifact_errors = _check_artifact_entry(
        artifact, label=f"scenario[{scenario}]", index=0, manifest_dir=manifest_dir
    )
    errors.extend(artifact_errors)
    if checked is None:
        return errors, None
    if checked.get("scenario") != scenario:
        errors.append(
            f"{prefix} artifact scenario mismatch: {checked.get('scenario')!r}"
        )
    if checked.get("scenario_mode") != expected_mode:
        errors.append(
            f"{prefix} artifact scenario_mode mismatch: {checked.get('scenario_mode')!r}"
        )
    if checked.get("environment") != manifest_environment:
        errors.append(f"{prefix} artifact environment differs from manifest")
    errors.extend(
        _source_binding_errors(checked, label=f"{prefix} artifact", current_source=current_source)
    )
    errors.extend(
        _raw_provenance_errors(
            checked,
            prefix=prefix,
            manifest_dir=manifest_dir,
            current_source=current_source,
            manifest_environment=manifest_environment,
        )
    )
    summary = checked.get("summary")
    if not isinstance(summary, Mapping):
        errors.append(f"{prefix} artifact summary missing")
    else:
        for field in required_fields:
            if field not in summary or summary[field] is None:
                errors.append(f"{prefix} summary missing required field {field!r}")
        if expected_mode == "normal" and scenario in COMPARABLE_NORMAL_SCENARIOS:
            errors.extend(
                _scenario_baseline_errors(
                    scenario=scenario,
                    entry=entry,
                    candidate_summary=summary,
                    manifest_dir=manifest_dir,
                    manifest_environment=manifest_environment,
                    policy=policy,
                    candidate_source=current_source,
                )
            )
    return errors, checked


def _scenario_coverage_errors(
    manifest: Mapping[str, Any],
    *,
    manifest_dir: Path,
    manifest_environment: Mapping[str, Any],
    current_source: Mapping[str, str],
    policy: Mapping[str, Any],
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    coverage = manifest.get("scenario_coverage")
    if not isinstance(coverage, Mapping):
        return (
            ["manifest.scenario_coverage must be a mapping"],
            ["manifest.scenario_coverage must be a mapping"],
            [],
        )
    normal_errors: list[str] = []
    fault_errors: list[str] = []
    artifacts: list[dict[str, Any]] = []
    for scenario, (expected_mode, required_fields) in SCENARIO_REQUIREMENTS.items():
        bucket = normal_errors if expected_mode == "normal" else fault_errors
        entry = coverage.get(scenario)
        if entry is None:
            bucket.append(f"missing required {expected_mode} scenario: {scenario}")
            continue
        errors, document = _scenario_artifact_errors(
            entry,
            scenario=scenario,
            expected_mode=expected_mode,
            required_fields=required_fields,
            manifest_dir=manifest_dir,
            manifest_environment=manifest_environment,
            current_source=current_source,
            policy=policy,
        )
        bucket.extend(errors)
        if document is not None and isinstance(entry, Mapping):
            artifact = entry.get("artifact")
            if isinstance(artifact, Mapping):
                artifacts.append(
                    {
                        "scenario": scenario,
                        "mode": expected_mode,
                        "path": artifact.get("path"),
                        "sha256": artifact.get("sha256"),
                        "bytes": artifact.get("bytes"),
                    }
                )
    return normal_errors, fault_errors, artifacts


def verify_manifest(manifest_path: Path) -> dict[str, Any]:
    manifest_path = manifest_path.resolve()
    failures: list[str] = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"passed": False, "failures": [f"cannot read manifest: {type(exc).__name__}"], "artifacts": []}
    if not isinstance(manifest, Mapping):
        return {"passed": False, "failures": ["manifest root must be a JSON object"], "artifacts": []}
    missing = [key for key in REQUIRED_MANIFEST_KEYS if key not in manifest]
    if missing:
        return {
            "passed": False,
            "failures": [f"missing manifest keys: {', '.join(missing)}"],
            "artifacts": [],
        }
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        failures.append(f"manifest_version must be {MANIFEST_VERSION}")
    if not isinstance(manifest.get("environment"), Mapping) or not manifest["environment"]:
        failures.append("manifest.environment must be a non-empty mapping")
    if not isinstance(manifest.get("policy"), Mapping):
        failures.append("manifest.policy must be a mapping")
    current_source = current_source_metadata()
    manifest_source = manifest.get("source")
    if not isinstance(manifest_source, Mapping):
        failures.append("manifest.source must bind current source revision/digest")
    else:
        if not isinstance(manifest_source.get("revision"), str) or not manifest_source["revision"].strip():
            failures.append("manifest.source.revision missing")
        if manifest_source.get("digest") != current_source["digest"]:
            failures.append(
                "manifest.source.digest mismatch: manifest="
                f"{manifest_source.get('digest')!r} current={current_source['digest']!r}"
            )

    comparator_name = str(manifest.get("comparator") or "run_profile_baseline.py")
    comparator_path = (manifest_path.parent / comparator_name).resolve()
    if not comparator_path.is_file():
        return {
            "passed": False,
            "failures": failures + [f"comparator not found: {comparator_name}"],
            "artifacts": [],
        }
    comparator = _load_comparator(comparator_path)

    documents: dict[str, list[dict[str, Any]]] = {"baseline": [], "candidate": []}
    digests: list[dict[str, Any]] = []
    for label in ("baseline", "candidate"):
        entries, entry_errors = _artifact_entries(manifest.get(label), label=label)
        failures.extend(entry_errors)
        for index, entry in enumerate(entries):
            document, artifact_errors = _check_artifact_entry(
                entry, label=label, index=index, manifest_dir=manifest_path.parent
            )
            failures.extend(artifact_errors)
            if document is None:
                continue
            failures.extend(
                f"{label}[{index}]: {item}"
                for item in comparator.baseline_document_errors(document)
            )
            failures.extend(_identity_errors(document, manifest=manifest, label=f"{label}[{index}]"))
            failures.extend(_version_errors(document, label=f"{label}[{index}]"))
            failures.extend(_synthetic_errors(document, label=f"{label}[{index}]"))
            if label == "candidate":
                failures.extend(
                    _candidate_evidence_errors(document, label=f"{label}[{index}]")
                )
                failures.extend(
                    _source_binding_errors(
                        document,
                        label=f"{label}[{index}]",
                        current_source=current_source,
                    )
                )
            else:
                failures.extend(
                    _baseline_source_binding_errors(
                        document,
                        label=f"{label}[{index}]",
                        current_source=current_source,
                    )
                )
            documents[label].append(document)
            digests.append(
                {
                    "role": label,
                    "index": index,
                    "path": entry["path"],
                    "sha256": entry["sha256"],
                    "bytes": entry["bytes"],
                }
            )

    policy = manifest.get("policy") if isinstance(manifest.get("policy"), Mapping) else {}
    normal_errors, fault_errors, scenario_artifacts = _scenario_coverage_errors(
        manifest,
        manifest_dir=manifest_path.parent,
        manifest_environment=manifest.get("environment") or {},
        current_source=current_source,
        policy=policy,
    )
    if failures:
        return {
            "passed": False,
            "failures": failures + normal_errors + fault_errors,
            "normal_passed": False,
            "fault_passed": False,
            "normal_failures": normal_errors,
            "fault_failures": fault_errors,
            "artifacts": digests,
            "scenario_artifacts": scenario_artifacts,
            "source": current_source,
            "manifest": str(manifest_path),
        }
    if manifest.get("scenario_mode") != "normal":
        normal_errors.append(
            "perf gate requires scenario_mode=normal (fault runs are evaluated separately)"
        )
    report = comparator.compare_run_artifacts(
        documents["baseline"],
        documents["candidate"],
        policy=manifest["policy"],
    )
    failures.extend(str(item) for item in report.get("failures", ()))
    if report.get("passed") is not True:
        failures.append("comparator gate did not pass")
    normal_passed = not failures and not normal_errors
    fault_passed = not fault_errors
    return {
        "passed": normal_passed and fault_passed,
        "failures": failures + normal_errors + fault_errors,
        "warnings": report.get("warnings", []),
        "normal_passed": normal_passed,
        "fault_passed": fault_passed,
        "normal_failures": failures + normal_errors,
        "fault_failures": fault_errors,
        "scenario": manifest.get("scenario"),
        "scenario_mode": manifest.get("scenario_mode"),
        "repeats": report.get("repeats"),
        "components": report.get("components"),
        "near_zero_metrics": report.get("near_zero_metrics", []),
        "policy": report.get("policy", manifest.get("policy")),
        "environment": manifest.get("environment"),
        "source": current_source,
        "artifacts": digests,
        "scenario_artifacts": scenario_artifacts,
        "manifest": str(manifest_path),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, help="path to perf-gate-manifest.json")
    args = parser.parse_args(argv)
    result = verify_manifest(Path(args.manifest))
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
