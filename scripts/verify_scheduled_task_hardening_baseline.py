#!/usr/bin/env python3
"""Verify the real pre-change baseline for scheduled-task-hardening.

The verifier fails closed on missing/forged/synthetic artifacts, environment or
source drift, mixed normal/skip samples, incomplete workload coverage, or missing
EXPLAIN (ANALYZE, BUFFERS) evidence. It is also the comparator used by the
follow-up hard gate; it never invokes pytest and never reads production data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_VERSION = 1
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
SOURCE_DIGEST_DIRS = ("apps", "packages", "migrations")
WORKSPACE_DIGEST_DIRS = ("apps", "packages", "migrations", "scripts", "tests", "config")
SOURCE_DIGEST_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".sql", ".json", ".toml", ".ini", ".yaml", ".yml"}
)
SKIPPED_PARTS = frozenset({"__pycache__", "node_modules", "dist", ".venv", ".mypy_cache"})
DEFAULT_POLICY: dict[str, Any] = {
    "min_repeats": 2,
    "normalization": "per_processed_occurrence",
    "io_tolerance_fraction": 0.0,
    "latency_tolerance_fraction": 0.1,
    "throughput_tolerance_fraction": 0.0,
    "shared_buffer_reads_absolute_tolerance": 0.0,
    "db_time_absolute_tolerance_ms": 0.0,
}


def _digest_paths(root: Path, directories: Sequence[str], suffixes: frozenset[str] | None) -> str:
    digest = hashlib.sha256()
    paths: list[Path] = []
    for base in directories:
        directory = root / base
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if not path.is_file():
                continue
            if suffixes is not None and path.suffix not in suffixes:
                continue
            parts = path.relative_to(root).parts
            if any(part in SKIPPED_PARTS for part in parts):
                continue
            paths.append(path)
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def compute_source_digest(root: Path = REPO_ROOT) -> str:
    return _digest_paths(root, SOURCE_DIGEST_DIRS, SOURCE_DIGEST_SUFFIXES)


def compute_workspace_digest(root: Path = REPO_ROOT) -> str:
    return _digest_paths(root, WORKSPACE_DIGEST_DIRS, None)


def source_metadata(root: Path = REPO_ROOT) -> dict[str, Any]:
    revision = "unknown"
    dirty = False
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
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        dirty = bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "revision": revision,
        "digest": compute_source_digest(root),
        "git_dirty": dirty,
        "workspace_digest": compute_workspace_digest(root),
    }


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


def load_manifest(manifest_path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    if not manifest_path.is_file():
        return None, [f"manifest missing: {manifest_path}"]
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, [f"manifest invalid JSON: {type(exc).__name__}"]
    if not isinstance(document, dict):
        return None, ["manifest root must be an object"]
    return document, []


def _check_artifact_index(
    document: Mapping[str, Any], manifest_dir: Path
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    raw = document.get("artifacts")
    if not isinstance(raw, list) or not raw:
        return {}, ["manifest.artifacts must be a non-empty list"]
    errors: list[str] = []
    docs: dict[str, dict[str, Any]] = {}
    for index, entry in enumerate(raw):
        label = f"artifacts[{index}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{label} must be a mapping")
            continue
        path, path_error = _resolve_artifact(manifest_dir, entry.get("path"))
        if path_error or path is None:
            errors.append(f"{label}: {path_error}")
            continue
        relative = str(entry["path"])
        if relative in docs:
            errors.append(f"{label} duplicate artifact path: {relative}")
            continue
        if not path.is_file():
            errors.append(f"{label} missing file: {relative}")
            continue
        size = path.stat().st_size
        if entry.get("bytes") != size:
            errors.append(f"{label} byte size mismatch: {relative}")
            continue
        if entry.get("sha256") != _sha256(path):
            errors.append(f"{label} sha256 mismatch: {relative}")
            continue
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{label} invalid JSON artifact: {type(exc).__name__}")
            continue
        if not isinstance(parsed, dict):
            errors.append(f"{label} artifact root must be an object")
            continue
        if parsed.get("collection_origin") != "real" or parsed.get("synthetic") is True:
            errors.append(f"{label} must be a real collection artifact, not synthetic")
            continue
        notes = str(parsed.get("notes") or "").lower()
        if "synthetic" in notes or "forged" in notes:
            errors.append(f"{label} synthetic/forged notes are not accepted")
            continue
        docs[relative] = parsed
    return docs, errors


def _check_environment(
    document: Mapping[str, Any], errors: list[str]
) -> dict[str, Any] | None:
    environment = document.get("environment")
    if not isinstance(environment, Mapping):
        errors.append("manifest.environment missing")
        return None
    env = dict(environment)
    if not str(env.get("pg_version") or "").startswith("15."):
        errors.append(f"environment.pg_version must be 15.x: {env.get('pg_version')!r}")
    if not str(env.get("redis_version") or "").startswith("6.2."):
        errors.append(f"environment.redis_version must be 6.2.x: {env.get('redis_version')!r}")
    if env.get("redis_role") != "master":
        errors.append(f"environment.redis_role must be master: {env.get('redis_role')!r}")
    if not isinstance(env.get("os"), str) or not env["os"].strip():
        errors.append("environment.os missing")
    if not isinstance(env.get("python"), str) or not env["python"].strip():
        errors.append("environment.python missing")
    if not isinstance(env.get("cpu_count"), int) or env["cpu_count"] <= 0:
        errors.append("environment.cpu_count invalid")
    source = env.get("source")
    if not isinstance(source, Mapping):
        errors.append("environment.source missing")
    else:
        revision = source.get("revision")
        digest = source.get("digest")
        if not isinstance(revision, str) or not revision.strip() or revision == "unknown":
            errors.append("environment.source.revision missing")
        if not isinstance(digest, str) or len(digest) != 64:
            errors.append("environment.source.digest invalid")
    workspace = env.get("workspace")
    if not isinstance(workspace, Mapping) or not isinstance(
        workspace.get("digest"), str
    ) or len(str(workspace.get("digest"))) != 64:
        errors.append("environment.workspace.digest invalid")
    return env


def _validate_artifact_identity(
    artifact: Mapping[str, Any],
    *,
    label: str,
    manifest: Mapping[str, Any],
    environment: Mapping[str, Any] | None,
) -> list[str]:
    errors: list[str] = []
    if artifact.get("collection_origin") != "real" or artifact.get("synthetic") is True:
        errors.append(f"{label} is not a real collection artifact")
    if environment is not None and artifact.get("environment") != dict(environment):
        errors.append(f"{label} environment differs from manifest")
    source = manifest.get("source")
    artifact_source = artifact.get("source")
    if not isinstance(artifact_source, Mapping):
        errors.append(f"{label} source metadata missing")
    elif isinstance(source, Mapping):
        if artifact_source.get("digest") != source.get("digest"):
            errors.append(f"{label} source digest differs from manifest")
        if artifact_source.get("revision") != source.get("revision"):
            errors.append(f"{label} source revision differs from manifest")
    return errors


def _check_repeat(
    repeat: Any, *, label: str, path_kind: str
) -> tuple[list[str], dict[str, Any] | None]:
    if not isinstance(repeat, Mapping):
        return [f"{label} must be an object"], None
    errors: list[str] = []
    succeeded = repeat.get("occurrences_succeeded")
    skipped = repeat.get("occurrences_skipped")
    executions = repeat.get("executions_created")
    for name, value in (
        ("occurrences_succeeded", succeeded),
        ("occurrences_skipped", skipped),
        ("executions_created", executions),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(f"{label}.{name} invalid")
    metrics = repeat.get("metrics")
    if not isinstance(metrics, Mapping):
        errors.append(f"{label}.metrics missing")
        return errors, None
    for key in REQUIRED_REPEAT_METRICS:
        if not _non_negative(metrics.get(key)):
            errors.append(f"{label}.metrics.{key} invalid")
    if _non_negative(metrics.get("wall_seconds")) and float(metrics["wall_seconds"]) <= 0:
        errors.append(f"{label}.metrics.wall_seconds must be positive")
    if (
        isinstance(metrics.get("console_material_calls"), (int, float))
        and not isinstance(metrics.get("console_material_calls"), bool)
        and float(metrics["console_material_calls"]) != int(metrics["console_material_calls"])
    ):
        errors.append(f"{label}.metrics.console_material_calls must be an integer")
    normalized = repeat.get("normalized")
    if not isinstance(normalized, Mapping):
        errors.append(f"{label}.normalized missing")
    else:
        for key in NORMALIZED_KEYS:
            if not _non_negative(normalized.get(key)):
                errors.append(f"{label}.normalized.{key} invalid")
    if not errors:
        if path_kind == "normal":
            if int(succeeded) <= 0:
                errors.append(f"{label} normal path requires successful occurrences")
            if int(skipped) != 0:
                errors.append(f"{label} normal path mixes skipped occurrences")
            if int(executions) != int(succeeded):
                errors.append(f"{label} normal path executions_created mismatch")
        elif path_kind == "skip":
            if int(succeeded) != 0 or int(executions) != 0:
                errors.append(f"{label} skip path must not create executions")
            if int(skipped) <= 0:
                errors.append(f"{label} skip path requires skipped occurrences")
        else:
            errors.append(f"{label} unknown path_kind {path_kind!r}")
    return errors, dict(repeat) if not errors else None


def _check_scenario_artifact(
    artifact: Mapping[str, Any],
    *,
    scenario_id: str,
    path_kind: str,
    manifest: Mapping[str, Any],
    environment: Mapping[str, Any] | None,
    min_repeats: int,
) -> tuple[list[str], dict[str, Any] | None]:
    label = f"scenario {scenario_id}"
    errors = _validate_artifact_identity(
        artifact, label=label, manifest=manifest, environment=environment
    )
    if artifact.get("scenario_id") != scenario_id:
        errors.append(f"{label} artifact scenario_id mismatch")
    if artifact.get("path_kind") != path_kind:
        errors.append(f"{label} artifact path_kind mismatch")
    repeats = artifact.get("repeats")
    if not isinstance(repeats, list) or len(repeats) < min_repeats:
        errors.append(f"{label} requires at least {min_repeats} repeats")
        return errors, None
    valid_repeats: list[dict[str, Any]] = []
    for index, repeat in enumerate(repeats):
        repeat_errors, valid = _check_repeat(
            repeat, label=f"{label}.repeats[{index}]", path_kind=path_kind
        )
        errors.extend(repeat_errors)
        if valid is not None:
            valid_repeats.append(valid)
    if errors:
        return errors, None
    totals = {
        "occurrences_succeeded": sum(int(r["occurrences_succeeded"]) for r in valid_repeats),
        "occurrences_skipped": sum(int(r["occurrences_skipped"]) for r in valid_repeats),
        "executions_created": sum(int(r["executions_created"]) for r in valid_repeats),
    }
    aggregate = artifact.get("aggregate")
    if not isinstance(aggregate, Mapping):
        errors.append(f"{label} aggregate missing")
    else:
        for key, value in totals.items():
            if aggregate.get(key) != value:
                errors.append(f"{label} aggregate.{key} mismatch")
        normalized = aggregate.get("normalized")
        if not isinstance(normalized, Mapping):
            errors.append(f"{label} aggregate.normalized missing")
        else:
            for key in NORMALIZED_KEYS:
                if not _non_negative(normalized.get(key)):
                    errors.append(f"{label} aggregate.normalized.{key} invalid")
    return errors, artifact if not errors else None


def _check_explain_artifact(
    artifact: Mapping[str, Any],
    *,
    explain_id: str,
    manifest: Mapping[str, Any],
    environment: Mapping[str, Any] | None,
) -> list[str]:
    label = f"explain {explain_id}"
    errors = _validate_artifact_identity(
        artifact, label=label, manifest=manifest, environment=environment
    )
    if artifact.get("explain_id") != explain_id:
        errors.append(f"{label} explain_id mismatch")
    if artifact.get("explain_analyze_buffers") is not True:
        errors.append(f"{label} must use EXPLAIN (ANALYZE, BUFFERS)")
    if not isinstance(artifact.get("sql"), str) or not artifact["sql"].strip():
        errors.append(f"{label} sql missing")
    plan = artifact.get("plan")
    if not isinstance(plan, (str, Mapping, list)) or not plan:
        errors.append(f"{label} plan missing")
    if isinstance(plan, str):
        lowered = plan.lower()
        markers = ("actual time", "buffers", "execution time", "shared hit blocks", "actual rows")
        if not any(marker in lowered for marker in markers):
            errors.append(f"{label} plan lacks actual time/buffers evidence")
    for key in ("execution_time_ms", "scan_rows", "shared_buffer_hits", "shared_buffer_reads"):
        if not _non_negative(artifact.get(key)):
            errors.append(f"{label}.{key} invalid")
    return errors


def validate_manifest(manifest_path: Path) -> tuple[list[str], dict[str, Any] | None]:
    manifest, errors = load_manifest(manifest_path)
    if manifest is None:
        return errors, None
    manifest_dir = manifest_path.resolve().parent
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        errors.append("manifest_version unsupported")
    if manifest.get("collection_origin") != "real":
        errors.append("manifest.collection_origin must be real")
    if manifest.get("scenario_mode") != "baseline":
        errors.append("manifest.scenario_mode must be baseline")
    source = manifest.get("source")
    if not isinstance(source, Mapping):
        errors.append("manifest.source missing")
    else:
        revision = source.get("revision")
        if not isinstance(revision, str) or not revision.strip() or revision == "unknown":
            errors.append("manifest.source.revision missing")
        if not isinstance(source.get("digest"), str) or len(str(source.get("digest"))) != 64:
            errors.append("manifest.source.digest invalid")
    if not isinstance(manifest.get("captured_at"), str) or not manifest["captured_at"].strip():
        errors.append("manifest.captured_at missing")
    environment = _check_environment(manifest, errors)
    policy = manifest.get("policy")
    min_repeats = 1
    if not isinstance(policy, Mapping):
        errors.append("manifest.policy missing")
    else:
        value = policy.get("min_repeats")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 2:
            min_repeats = value
        else:
            errors.append("manifest.policy.min_repeats must be >= 2")
        if policy.get("normalization") != "per_processed_occurrence":
            errors.append("manifest.policy.normalization unsupported")
        # The baseline policy is the sole owner of the performance constraints.
        if float(policy.get("io_tolerance_fraction", 0.0)) != 0.0:
            errors.append("manifest.policy.io_tolerance_fraction must be 0")
        if float(policy.get("throughput_tolerance_fraction", 0.0)) != 0.0:
            errors.append("manifest.policy.throughput_tolerance_fraction must be 0")
        if float(policy.get("latency_tolerance_fraction", 0.0)) > 0.1:
            errors.append("manifest.policy.latency_tolerance_fraction too permissive")
        if float(policy.get("shared_buffer_reads_absolute_tolerance", 0.0)) != 0.0:
            errors.append("manifest.policy.shared_buffer_reads_absolute_tolerance must be 0")
        if float(policy.get("db_time_absolute_tolerance_ms", 0.0)) != 0.0:
            errors.append("manifest.policy.db_time_absolute_tolerance_ms must be 0")
    artifacts, artifact_errors = _check_artifact_index(manifest, manifest_dir)
    errors.extend(artifact_errors)
    scenarios_raw = manifest.get("scenarios")
    scenario_docs: dict[str, dict[str, Any]] = {}
    if not isinstance(scenarios_raw, list):
        errors.append("manifest.scenarios must be a list")
    else:
        seen: dict[str, str] = {}
        for index, entry in enumerate(scenarios_raw):
            if not isinstance(entry, Mapping):
                errors.append(f"manifest.scenarios[{index}] invalid")
                continue
            scenario_id = entry.get("id")
            path_kind = entry.get("path_kind")
            relative = entry.get("artifact")
            if not isinstance(scenario_id, str) or not isinstance(path_kind, str):
                errors.append(f"manifest.scenarios[{index}] id/path_kind invalid")
                continue
            if scenario_id in seen:
                errors.append(f"duplicate scenario: {scenario_id}")
                continue
            seen[scenario_id] = path_kind
            if scenario_id not in REQUIRED_SCENARIOS:
                errors.append(f"unexpected scenario: {scenario_id}")
                continue
            if path_kind != REQUIRED_SCENARIOS[scenario_id]:
                errors.append(f"scenario {scenario_id} path_kind must be {REQUIRED_SCENARIOS[scenario_id]}")
            if not isinstance(relative, str) or relative not in artifacts:
                errors.append(f"scenario {scenario_id} artifact missing from artifacts index")
                continue
            scenario_errors, document = _check_scenario_artifact(
                artifacts[relative],
                scenario_id=scenario_id,
                path_kind=path_kind,
                manifest=manifest,
                environment=environment,
                min_repeats=min_repeats,
            )
            errors.extend(scenario_errors)
            if document is not None:
                scenario_docs[scenario_id] = document
        for scenario_id in REQUIRED_SCENARIOS:
            if scenario_id not in seen:
                errors.append(f"required scenario missing: {scenario_id}")
    explains_raw = manifest.get("explain")
    explained: set[str] = set()
    if not isinstance(explains_raw, list):
        errors.append("manifest.explain must be a list")
    else:
        for index, entry in enumerate(explains_raw):
            if not isinstance(entry, Mapping):
                errors.append(f"manifest.explain[{index}] invalid")
                continue
            explain_id = entry.get("id")
            relative = entry.get("artifact")
            if not isinstance(explain_id, str) or not isinstance(relative, str):
                errors.append(f"manifest.explain[{index}] id/artifact invalid")
                continue
            if explain_id in explained:
                errors.append(f"duplicate explain id: {explain_id}")
                continue
            explained.add(explain_id)
            if explain_id not in REQUIRED_EXPLAINS:
                errors.append(f"unexpected explain id: {explain_id}")
                continue
            if relative not in artifacts:
                errors.append(f"explain {explain_id} artifact missing from artifacts index")
                continue
            errors.extend(
                _check_explain_artifact(
                    artifacts[relative],
                    explain_id=explain_id,
                    manifest=manifest,
                    environment=environment,
                )
            )
        for explain_id in REQUIRED_EXPLAINS:
            if explain_id not in explained:
                errors.append(f"required explain missing: {explain_id}")
    coverage = manifest.get("coverage")
    if not isinstance(coverage, Mapping):
        errors.append("manifest.coverage missing")
    else:
        if not coverage.get("normal_path") or not coverage.get("skip_path"):
            errors.append("manifest.coverage must record normal_path and skip_path separately")
    if errors:
        return errors, None
    return [], {
        "manifest": manifest,
        "scenarios": scenario_docs,
        "artifacts": artifacts,
    }


def _average(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _scenario_summary(document: Mapping[str, Any]) -> dict[str, Any]:
    repeats = document["repeats"]
    normalized: dict[str, float] = {}
    for key in NORMALIZED_KEYS:
        normalized[key] = _average([float(r["normalized"][key]) for r in repeats])
    return {
        "path_kind": document["path_kind"],
        "normalized": normalized,
        "throughput_occ_per_sec": _average(
            [float(r["metrics"]["throughput_occ_per_sec"]) for r in repeats]
        ),
        "p95_latency_ms": _average([float(r["metrics"]["p95_latency_ms"]) for r in repeats]),
        "p99_latency_ms": _average([float(r["metrics"]["p99_latency_ms"]) for r in repeats]),
    }


def compare_scenario_documents(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Compare optimized candidate against baseline; return regression errors."""
    errors: list[str] = []
    policy = {**DEFAULT_POLICY, **(policy or {})}
    for label, doc in (("baseline", baseline), ("candidate", candidate)):
        if doc.get("collection_origin") != "real" or doc.get("synthetic") is True:
            errors.append(f"{label} must be a real artifact")
        if not isinstance(doc.get("repeats"), list) or not doc["repeats"]:
            errors.append(f"{label} repeats missing")
        if not isinstance(doc.get("aggregate"), Mapping):
            errors.append(f"{label} aggregate missing")
    if errors:
        return errors
    if baseline.get("path_kind") != candidate.get("path_kind"):
        errors.append("baseline and candidate path_kind differ")
        return errors
    def _runtime_env(document: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in (document.get("environment") or {}).items()
            if key not in {"source", "workspace"}
        }

    if _runtime_env(baseline) != _runtime_env(candidate):
        errors.append("baseline and candidate environment differ")
    base = _scenario_summary(baseline)
    cand = _scenario_summary(candidate)
    io_tol = float(policy.get("io_tolerance_fraction", 0.0))
    reads_floor = float(policy.get("shared_buffer_reads_absolute_tolerance", 0.0))
    db_time_floor = float(policy.get("db_time_absolute_tolerance_ms", 0.0))
    for key in NORMALIZED_KEYS:
        limit = base["normalized"][key] * (1.0 + io_tol) + 1e-9
        if key == "shared_buffer_reads":
            limit += max(0.0, reads_floor)
        if key == "db_time_ms":
            limit += max(0.0, db_time_floor)
        if cand["normalized"][key] > limit:
            errors.append(
                f"normalized {key} regressed: baseline={base['normalized'][key]:.6g} "
                f"candidate={cand['normalized'][key]:.6g}"
            )
    latency_tol = float(policy.get("latency_tolerance_fraction", 0.0))
    for key in ("p95_latency_ms", "p99_latency_ms"):
        limit = base[key] * (1.0 + latency_tol) + 1e-9
        if cand[key] > limit:
            errors.append(
                f"{key} regressed: baseline={base[key]:.6g} candidate={cand[key]:.6g}"
            )
    throughput_tol = float(policy.get("throughput_tolerance_fraction", 0.0))
    floor = base["throughput_occ_per_sec"] * (1.0 - throughput_tol) - 1e-9
    if cand["throughput_occ_per_sec"] < floor:
        errors.append(
            "throughput regressed: "
            f"baseline={base['throughput_occ_per_sec']:.6g} "
            f"candidate={cand['throughput_occ_per_sec']:.6g}"
        )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)
    errors, _ = validate_manifest(args.manifest)
    if errors:
        print(json.dumps({"status": "FAILED", "errors": errors}, ensure_ascii=False))
        return 1
    print(json.dumps({"status": "PASSED", "errors": []}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
