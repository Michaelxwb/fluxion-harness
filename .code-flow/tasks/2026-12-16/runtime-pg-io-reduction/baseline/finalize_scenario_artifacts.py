#!/usr/bin/env python3
"""Build final scenario artifact JSON files and the perf-gate manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_profile_baseline import source_metadata  # noqa: E402

SCENARIOS = HERE / "perf-gate" / "scenarios"
RAW = SCENARIOS / "raw"
BASELINE_DIR = SCENARIOS / "baseline"


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _copy_raw(source: Path, name: str) -> Path:
    target = RAW / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target


def _raw_source(path: Path, *, baseline: bool = False) -> dict[str, Any]:
    doc = _read(path)
    source = doc.get("source")
    if not isinstance(source, dict) or not source.get("digest") or not source.get("revision"):
        raise ValueError(f"raw artifact lacks collection-time source binding: {path}")
    current = source_metadata()["digest"]
    if baseline and source["digest"] == current:
        raise ValueError(f"baseline raw artifact has current source digest: {path}")
    if not baseline and source["digest"] != current:
        raise ValueError(f"raw artifact source digest does not match current source: {path}")
    return source


def _raw_environment(path: Path) -> dict[str, Any]:
    environment = _read(path).get("environment")
    if not isinstance(environment, dict) or not environment:
        raise ValueError(f"raw artifact lacks environment metadata: {path}")
    return environment


def _artifact(path: Path, manifest_dir: Path) -> dict[str, Any]:
    relative = path.relative_to(manifest_dir).as_posix()
    payload = path.read_bytes()
    return {
        "path": relative,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
    }


def _source_document(
    scenario: str,
    mode: str,
    summary: dict[str, Any],
    *,
    source: dict[str, Any],
    environment: dict[str, Any],
    raw_artifact: Path | None = None,
    raw_artifacts: dict[str, Path | Sequence[Path]] | None = None,
    cpu_artifact: Path | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "scenario": scenario,
        "scenario_mode": mode,
        "source": source,
        "environment": environment,
        "summary": summary,
    }
    if raw_artifact is not None:
        document["raw_artifact"] = _artifact(raw_artifact, HERE)
    if raw_artifacts is not None:
        document["raw_artifacts"] = {
            label: (
                [_artifact(path, HERE) for path in value]
                if isinstance(value, (list, tuple))
                else _artifact(value, HERE)
            )
            for label, value in raw_artifacts.items()
        }
    if cpu_artifact is not None:
        document["cpu_artifact"] = _artifact(cpu_artifact, HERE)
    return document


def _raw_wrapper(
    scenario: str,
    raw_path: Path,
    summary: dict[str, Any],
    *,
    baseline: bool = False,
    mode: str = "normal",
    cpu_artifact: Path | None = None,
) -> dict[str, Any]:
    source = _raw_source(raw_path, baseline=baseline)
    environment = _raw_environment(raw_path)
    return _source_document(
        scenario,
        mode,
        summary,
        source=source,
        environment=environment,
        raw_artifact=raw_path,
        cpu_artifact=cpu_artifact,
    )


def _raw_wrapper_many(
    scenario: str,
    raw_paths: dict[str, Path | Sequence[Path]],
    summary: dict[str, Any],
    *,
    baseline: bool = False,
) -> dict[str, Any]:
    if not raw_paths:
        raise ValueError("raw_paths required")
    flattened: list[Path] = []
    for value in raw_paths.values():
        flattened.extend(value if isinstance(value, (list, tuple)) else [value])
    sources = [_raw_source(path, baseline=baseline) for path in flattened]
    environments = [_raw_environment(path) for path in flattened]
    if any(item.get("digest") != sources[0].get("digest") for item in sources[1:]):
        raise ValueError("capacity profile raw source digests differ")
    if any(item != environments[0] for item in environments[1:]):
        raise ValueError("capacity profile raw environments differ")
    return _source_document(
        scenario,
        "normal",
        summary,
        source=sources[0],
        environment=environments[0],
        raw_artifacts=raw_paths,
    )


def _single_run_summary(path: Path) -> tuple[dict[str, Any], Path]:
    doc = _read(path)
    logical = doc["io_summary"]["logical"]
    summary = {
        "status": "passed" if doc["run"]["status"] == "COMPLETED" else "failed",
        "run_status": doc["run"]["status"],
        "wall_sec": doc["run"]["wall_sec"],
        "logical_io_bytes": logical["logical_io_bytes"],
        "sql_calls": logical["components"]["sql_calls"],
        "transactions": logical["components"]["transactions"],
        "events_total": doc["run"]["events_total"],
        "audits": doc["run"]["audits"],
    }
    return summary, path


def _parse_cpu(path: Path) -> dict[str, Any]:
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
        raise ValueError(f"no runtime CPU samples in {path}")
    return {
        "runtime_cpu_pct": round(
            sum(item["mean"] for item in runtime) / len(runtime), 1
        ),
        "runtime_cpu_by_process_pct": {
            "processes": len(runtime),
            "mean_across_processes": round(
                sum(item["mean"] for item in runtime) / len(runtime), 1
            ),
            "max_process_mean": round(max(item["mean"] for item in runtime), 1),
            "max_sample": round(max(item["max"] for item in runtime), 1),
        },
    }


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


def _median_dicts(dicts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    keys: set[str] = set()
    for item in dicts:
        keys.update(item)
    if not keys:
        return {}
    result: dict[str, Any] = {}
    for key in sorted(keys):
        values = [float(item.get(key, 0.0)) for item in dicts]
        median = _median_value(values)
        result[key] = median
    return result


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


def _capacity_summary(
    smoke: dict[str, Any], *, include_cpu: Path | None = None
) -> dict[str, Any]:
    exitstatus = smoke.get("pytest_exitstatus")
    if not isinstance(exitstatus, int) or isinstance(exitstatus, bool):
        raise ValueError("capacity raw artifact lacks real pytest_exitstatus")
    runtime = smoke["unit_metrics"]["agent-runtime"]
    event_tail_wakeups = float(runtime.get('event_tail_hub_total{outcome="wakeup"}', 0.0))
    event_tail_fallback_polls = float(
        runtime.get('event_tail_hub_total{outcome="fallback_poll"}', 0.0)
    )
    background_by_stage: dict[str, float] = {}
    for key, value in runtime.items():
        if not key.startswith("db_statements_total") or 'stage="bg:' not in key:
            continue
        stage = key.split('stage="', 1)[1].split('"', 1)[0]
        background_by_stage[stage] = float(value)
    background_sql = sum(background_by_stage.values())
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
    wakeup_hint_events: dict[str, float] = {}
    for key, value in runtime.items():
        if not key.startswith("runtime_wakeup_hint_total{") or float(value) == 0:
            continue
        topic = key.split('topic="', 1)[1].split('"', 1)[0]
        event = key.split('event="', 1)[1].split('"', 1)[0]
        wakeup_hint_events[f"{topic}:{event}"] = float(value)
    model_control_failed = float(
        runtime.get('runtime_maintenance_total{loop="model_control",status="failed"}', 0.0)
    )
    completed = int(smoke["completed"])
    wall = float(smoke["wall_seconds"])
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
    passed = (
        exitstatus == 0
        and completed == int(smoke["users"])
        and int(smoke["admitted"]) == int(smoke["users"])
        and maintenance_failed == 0
        and model_control_failed == 0
    )
    summary: dict[str, Any] = {
        "status": "passed" if passed else "failed",
        "pytest_exitstatus": exitstatus,
        "users": smoke["users"],
        "admitted": smoke["admitted"],
        "completed": smoke["completed"],
        "system_error_ratio": smoke["system_error_ratio"],
        "admission_p95_ms": smoke["admission_ms"]["p95"],
        "first_delta_p95_ms": smoke["first_delta_ms"]["p95"],
        "wall_seconds": smoke["wall_seconds"],
        "event_tail_wakeups": event_tail_wakeups,
        "event_tail_fallback_polls": event_tail_fallback_polls,
        "background_sql_statements": background_sql,
        "background_sql_by_stage": background_by_stage,
        "events_batched": events_batched,
        "maintenance_ok_total": maintenance_ok,
        "maintenance_failed": maintenance_failed,
        "wakeup_hint_events": wakeup_hint_events,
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
    if include_cpu is not None:
        summary.update(_parse_cpu(include_cpu))
    return summary


def _capacity_1000_summary(raw: Path, cpu: Path | None) -> dict[str, Any]:
    return _capacity_summary(_read(raw), include_cpu=cpu)


def _capacity_400_600_800_summary(
    raw_paths: dict[str, Path | Sequence[Path]]
) -> dict[str, Any]:
    if set(raw_paths) != {"400", "600", "800"}:
        raise ValueError(f"capacity profiles must be 400/600/800: {sorted(raw_paths)}")
    profiles: dict[str, Any] = {}
    passed = True
    for label, value in raw_paths.items():
        paths = list(value) if isinstance(value, (list, tuple)) else [value]
        if label == "600" and len(paths) < 3:
            raise ValueError("capacity 600 requires at least three A/B repeats")
        summaries: list[dict[str, Any]] = []
        for path in paths:
            doc = _read(path)
            if int(doc.get("users", -1)) != int(label):
                raise ValueError(f"capacity profile {label} raw users mismatch")
            summaries.append(_capacity_summary(doc))
        profile = _median_capacity_summary(summaries)
        profiles[label] = profile
        if profile["status"] != "passed":
            passed = False
    return {"profiles": profiles, "status": "passed" if passed else "failed"}


def _tool_summary(raw: Path) -> dict[str, Any]:
    doc = _read(raw)
    profile = doc["profile"]
    logical = doc["io_summary"]["logical"]
    return {
        "models": profile["model_calls_planned"],
        "tools": profile["tool_calls_planned"],
        "status": "passed" if doc["run"]["status"] == "COMPLETED" else "failed",
        "run_status": doc["run"]["status"],
        "wall_sec": doc["run"]["wall_sec"],
        "logical_io_bytes": logical["logical_io_bytes"],
        "sql_calls": logical["components"]["sql_calls"],
        "transactions": logical["components"]["transactions"],
        "execution_kind": "single_run_tool_loop",
    }


def _long_draft_summary(raw: Path) -> dict[str, Any]:
    doc = _read(raw)
    activity = doc["run_window"]["activity"]
    return {
        "command_duration_sec": 60,
        "max_pg_tx_age_sec": activity["max_xact_age_sec"],
        "max_idle_tx_age_sec": activity["max_idle_tx_age_sec"],
        "status": "passed" if doc["run"]["status"] == "COMPLETED" else "failed",
        "run_status": doc["run"]["status"],
        "wall_sec": doc["run"]["wall_sec"],
    }


def _egress_artifact_summary(raw: Path) -> dict[str, Any]:
    doc = _read(raw)
    logical = doc["io_summary"]["logical"]
    egress_calls = int(doc["run"]["audits"].get("egress_audit", 0))
    artifacts = int(doc["run"].get("artifact_registrations", 0))
    passed = (
        doc["run"]["status"] == "COMPLETED"
        and egress_calls > 0
        and artifacts > 0
    )
    return {
        "status": "passed" if passed else "failed",
        "run_status": doc["run"]["status"],
        "wall_sec": doc["run"]["wall_sec"],
        "logical_io_bytes": logical["logical_io_bytes"],
        "sql_calls": logical["components"]["sql_calls"],
        "transactions": logical["components"]["transactions"],
        "egress_calls": egress_calls,
        "artifact_registrations": artifacts,
    }


def _direct_raw_summary(path: Path) -> dict[str, Any]:
    summary = _read(path).get("summary")
    if not isinstance(summary, dict):
        raise ValueError(f"scenario artifact summary missing: {path}")
    return summary


def _wrap_candidate_direct(
    scenario: str, raw_path: Path, *, mode: str = "normal"
) -> dict[str, Any]:
    summary = _direct_raw_summary(raw_path)
    return _raw_wrapper(scenario, raw_path, summary, baseline=False, mode=mode)


def _wrap_baseline_direct(
    scenario: str, raw_path: Path
) -> dict[str, Any]:
    summary = _direct_raw_summary(raw_path)
    return _raw_wrapper(scenario, raw_path, summary, baseline=True)


def _wrap_baseline_profile(
    scenario: str,
    raw_path: Path,
    summary: dict[str, Any],
) -> dict[str, Any]:
    return _raw_wrapper(scenario, raw_path, summary, baseline=True)


def _copy_model_control_baseline(name: str, source: Path) -> Path:
    source_doc = _read(source)
    _raw_source(source, baseline=True)
    if source_doc.get("scenario") != name:
        raise ValueError(f"baseline scenario identity mismatch: {source}")
    target = BASELINE_DIR / f"{name}.json"
    _write(target, source_doc)
    return target


def build_scenario_documents(args: argparse.Namespace) -> None:
    single_summary, single_raw = _single_run_summary(HERE / "perf-gate" / "candidate-run1.json")
    for candidate_path in (
        HERE / "perf-gate" / "candidate-run1.json",
        HERE / "perf-gate" / "candidate-run2.json",
    ):
        _raw_source(candidate_path)
    cap1000_raw = _copy_raw(Path(args.capacity_1000_raw), "capacity_1000x1.raw.json")
    cap1000_cpu = _copy_raw(Path(args.capacity_1000_cpu), "capacity_1000x1.cpu.txt")
    cap_profile_raws: dict[str, Path | list[Path]] = {
        "400": _copy_raw(Path(args.capacity_400_raw), "capacity_400.raw.json"),
        "600": [
            _copy_raw(Path(args.capacity_600_raw), "capacity_600.raw.json"),
            _copy_raw(
                Path(args.capacity_600_repeat2_raw), "capacity_600.run2.raw.json"
            ),
            _copy_raw(
                Path(args.capacity_600_repeat3_raw), "capacity_600.run3.raw.json"
            ),
        ],
        "800": _copy_raw(Path(args.capacity_800_raw), "capacity_800.raw.json"),
    }
    flattened_raws = [cap1000_raw]
    for value in cap_profile_raws.values():
        flattened_raws.extend(value if isinstance(value, list) else [value])
    for path in flattened_raws:
        _raw_source(path)
    task_raw = _copy_raw(Path(args.task_50x50_raw), "task_50x50.raw.json")
    long_raw = _copy_raw(Path(args.long_draft_raw), "long_draft.raw.json")
    egress_raw = _copy_raw(Path(args.egress_artifact_raw), "egress_artifact_registration.raw.json")
    idle_raw = _copy_raw(Path(args.idle_multi_replica_raw), "idle_multi_replica.raw.json")
    pg_disconnect_raw = _copy_raw(
        Path(args.pg_disconnect_recovery_raw), "pg_disconnect_recovery.raw.json"
    )
    for path in (task_raw, long_raw, egress_raw, idle_raw, pg_disconnect_raw):
        _raw_source(path)

    documents = {
        "single_run_195_193": _raw_wrapper(
            "single_run_195_193", single_raw, single_summary
        ),
        "capacity_1000x1": _raw_wrapper(
            "capacity_1000x1",
            cap1000_raw,
            _capacity_1000_summary(cap1000_raw, cap1000_cpu),
            cpu_artifact=cap1000_cpu,
        ),
        "capacity_400_600_800": _raw_wrapper_many(
            "capacity_400_600_800",
            cap_profile_raws,
            _capacity_400_600_800_summary(cap_profile_raws),
        ),
        "task_50x50": _raw_wrapper("task_50x50", task_raw, _tool_summary(task_raw)),
        "long_draft": _raw_wrapper("long_draft", long_raw, _long_draft_summary(long_raw)),
        "egress_artifact_registration": _raw_wrapper(
            "egress_artifact_registration", egress_raw, _egress_artifact_summary(egress_raw)
        ),
        "idle_multi_replica": _wrap_candidate_direct("idle_multi_replica", idle_raw),
        "pg_disconnect_recovery": _wrap_candidate_direct(
            "pg_disconnect_recovery", pg_disconnect_raw, mode="fault"
        ),
    }
    for name, document in documents.items():
        _write(SCENARIOS / f"{name}.json", document)


def build_baseline_documents(args: argparse.Namespace) -> dict[str, Path]:
    baseline_single = (
        HERE / "perf-gate" / "baseline-source-run1.json",
        HERE / "perf-gate" / "baseline-source-run2.json",
    )
    for source_path, target in zip(
        (Path(args.baseline_single_run1_raw), Path(args.baseline_single_run2_raw)),
        baseline_single,
        strict=True,
    ):
        _raw_source(source_path, baseline=True)
        shutil.copyfile(source_path, target)
    cap1000_raw = _copy_raw(
        Path(args.baseline_capacity_1000_raw), "baseline/capacity_1000x1.raw.json"
    )
    cap1000_cpu = _copy_raw(
        Path(args.baseline_capacity_1000_cpu), "baseline/capacity_1000x1.cpu.txt"
    )
    cap_profile_raws: dict[str, Path | list[Path]] = {
        "400": _copy_raw(
            Path(args.baseline_capacity_400_raw), "baseline/capacity_400.raw.json"
        ),
        "600": [
            _copy_raw(
                Path(args.baseline_capacity_600_raw),
                "baseline/capacity_600.raw.json",
            ),
            _copy_raw(
                Path(args.baseline_capacity_600_repeat2_raw),
                "baseline/capacity_600.run2.raw.json",
            ),
            _copy_raw(
                Path(args.baseline_capacity_600_repeat3_raw),
                "baseline/capacity_600.run3.raw.json",
            ),
        ],
        "800": _copy_raw(
            Path(args.baseline_capacity_800_raw), "baseline/capacity_800.raw.json"
        ),
    }
    task_raw = _copy_raw(Path(args.baseline_task_50x50_raw), "baseline/task_50x50.raw.json")
    long_raw = _copy_raw(Path(args.baseline_long_draft_raw), "baseline/long_draft.raw.json")
    egress_raw = _copy_raw(
        Path(args.baseline_egress_artifact_raw), "baseline/egress_artifact_registration.raw.json"
    )
    idle_raw = _copy_raw(
        Path(args.baseline_idle_multi_replica_raw), "baseline/idle_multi_replica.raw.json"
    )
    documents = {
        "capacity_1000x1": _raw_wrapper(
            "capacity_1000x1",
            cap1000_raw,
            _capacity_1000_summary(cap1000_raw, cap1000_cpu),
            baseline=True,
            cpu_artifact=cap1000_cpu,
        ),
        "capacity_400_600_800": _raw_wrapper_many(
            "capacity_400_600_800",
            cap_profile_raws,
            _capacity_400_600_800_summary(cap_profile_raws),
            baseline=True,
        ),
        "task_50x50": _wrap_baseline_profile(
            "task_50x50", task_raw, _tool_summary(task_raw)
        ),
        "long_draft": _wrap_baseline_profile(
            "long_draft", long_raw, _long_draft_summary(long_raw)
        ),
        "egress_artifact_registration": _wrap_baseline_profile(
            "egress_artifact_registration",
            egress_raw,
            _egress_artifact_summary(egress_raw),
        ),
        "idle_multi_replica": _wrap_baseline_direct("idle_multi_replica", idle_raw),
    }
    paths: dict[str, Path] = {}
    for name, document in documents.items():
        target = BASELINE_DIR / f"{name}.json"
        _write(target, document)
        paths[name] = target
    for name, source_path in (
        ("cleanup_50_122_per_sec", Path(args.baseline_cleanup_artifact)),
        ("retained_100k_500k", Path(args.baseline_retained_artifact)),
    ):
        paths[name] = _copy_model_control_baseline(name, source_path)
    return paths


def build_manifest(baseline_paths: dict[str, Path]) -> None:
    manifest_path = HERE / "perf-gate-manifest.json"
    manifest = _read(manifest_path)
    source = source_metadata()
    baseline_single_path = HERE / "perf-gate" / "baseline-source-run1.json"
    baseline_doc = _read(baseline_single_path)
    manifest["environment"] = dict(baseline_doc["environment"])
    manifest["source"] = source
    hardware = dict(manifest.get("hardware", {}))
    hardware["candidate_code_ref"] = (
        f"{source['revision']} source-digest:{source['digest']}"
    )
    baseline_source = _raw_source(baseline_single_path, baseline=True)
    hardware["baseline_code_ref"] = (
        f"{baseline_source['revision']} source-digest:{baseline_source['digest']}"
    )
    manifest["hardware"] = hardware
    manifest["baseline"] = [
        _artifact(HERE / "perf-gate" / f"baseline-source-run{index}.json", HERE)
        for index in (1, 2)
    ]
    manifest["candidate"] = [
        _artifact(HERE / "perf-gate" / f"candidate-run{index}.json", HERE)
        for index in (1, 2)
    ]
    required = (
        ("single_run_195_193", "normal"),
        ("capacity_1000x1", "normal"),
        ("task_50x50", "normal"),
        ("capacity_400_600_800", "normal"),
        ("long_draft", "normal"),
        ("egress_artifact_registration", "normal"),
        ("idle_multi_replica", "normal"),
        ("cleanup_50_122_per_sec", "normal"),
        ("retained_100k_500k", "normal"),
        ("redis_cluster_failover_unavailable", "fault"),
        ("recovery_10k_100k_500k_leader_switch", "fault"),
        ("pg_disconnect_recovery", "fault"),
    )
    comparable = {
        "capacity_1000x1",
        "capacity_400_600_800",
        "task_50x50",
        "long_draft",
        "egress_artifact_registration",
        "idle_multi_replica",
        "cleanup_50_122_per_sec",
        "retained_100k_500k",
    }
    coverage: dict[str, Any] = {}
    for scenario, mode in required:
        path = SCENARIOS / f"{scenario}.json"
        document = _read(path)
        if document.get("scenario") != scenario or document.get("scenario_mode") != mode:
            raise ValueError(f"scenario artifact identity mismatch: {path}")
        if document.get("source", {}).get("digest") != source["digest"]:
            raise ValueError(f"scenario artifact source digest mismatch: {path}")
        if document.get("environment") != manifest["environment"]:
            raise ValueError(f"scenario artifact environment mismatch: {path}")
        entry: dict[str, Any] = {
            "mode": mode,
            "status": document["summary"].get("status", "failed"),
            "artifact": _artifact(path, HERE),
        }
        if scenario in comparable:
            baseline_path = baseline_paths[scenario]
            baseline_document = _read(baseline_path)
            if baseline_document.get("source", {}).get("digest") == source["digest"]:
                raise ValueError(f"baseline scenario uses current source: {baseline_path}")
            if baseline_document.get("environment") != manifest["environment"]:
                raise ValueError(f"baseline scenario environment mismatch: {baseline_path}")
            entry["baseline"] = _artifact(baseline_path, HERE)
        coverage[scenario] = entry
    manifest["scenario_coverage"] = coverage
    manifest["coverage"] = {
        "executed": [
            "single_run_195_193 x2 baseline + x2 current-source candidate",
            "1000x1 capacity current-source run with CPU sampling",
            "400/600/800 scaled capacity runs",
            "task_50x50 single-run 50-tool loop",
            "long_draft 60s Draft Shell command",
            "egress_artifact_registration real MCP egress + write/deliver artifact",
            "idle_multi_replica 2-runtime idle window",
            "pg_disconnect_recovery real pg_terminate_backend during RUNNING",
            "cleanup 50/s and 122/s sustained due-tombstone drain",
            "retained 10k/100k/500k recovery + leader switch",
            "Redis Cluster failover + unavailable fail-closed",
        ],
        "local_measurement_note": (
            "All numbers are from local isolated PG/Redis stacks; local diagnostics only, "
            "not production capacity conclusions."
        ),
    }
    _write(manifest_path, manifest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capacity-1000-raw", required=True)
    parser.add_argument("--capacity-1000-cpu", required=True)
    parser.add_argument("--capacity-400-raw", required=True)
    parser.add_argument("--capacity-600-raw", required=True)
    parser.add_argument("--capacity-600-repeat2-raw", required=True)
    parser.add_argument("--capacity-600-repeat3-raw", required=True)
    parser.add_argument("--capacity-800-raw", required=True)
    parser.add_argument("--task-50x50-raw", required=True)
    parser.add_argument("--long-draft-raw", required=True)
    parser.add_argument("--egress-artifact-raw", required=True)
    parser.add_argument("--idle-multi-replica-raw", required=True)
    parser.add_argument("--pg-disconnect-recovery-raw", required=True)
    parser.add_argument("--baseline-single-run1-raw", required=True)
    parser.add_argument("--baseline-single-run2-raw", required=True)
    parser.add_argument("--baseline-capacity-1000-raw", required=True)
    parser.add_argument("--baseline-capacity-1000-cpu", required=True)
    parser.add_argument("--baseline-capacity-400-raw", required=True)
    parser.add_argument("--baseline-capacity-600-raw", required=True)
    parser.add_argument("--baseline-capacity-600-repeat2-raw", required=True)
    parser.add_argument("--baseline-capacity-600-repeat3-raw", required=True)
    parser.add_argument("--baseline-capacity-800-raw", required=True)
    parser.add_argument("--baseline-task-50x50-raw", required=True)
    parser.add_argument("--baseline-long-draft-raw", required=True)
    parser.add_argument("--baseline-egress-artifact-raw", required=True)
    parser.add_argument("--baseline-idle-multi-replica-raw", required=True)
    parser.add_argument("--baseline-cleanup-artifact", required=True)
    parser.add_argument("--baseline-retained-artifact", required=True)
    args = parser.parse_args()
    build_scenario_documents(args)
    baseline_paths = build_baseline_documents(args)
    build_manifest(baseline_paths)
    print("scenario artifacts and manifest updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
