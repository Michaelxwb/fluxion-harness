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
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MANIFEST_VERSION = 1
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

    if failures:
        return {
            "passed": False,
            "failures": failures,
            "artifacts": digests,
            "manifest": str(manifest_path),
        }
    if manifest.get("scenario_mode") != "normal":
        failures.append("perf gate requires scenario_mode=normal (fault runs are evaluated separately)")
    report = comparator.compare_run_artifacts(
        documents["baseline"],
        documents["candidate"],
        policy=manifest["policy"],
    )
    failures.extend(str(item) for item in report.get("failures", ()))
    if report.get("passed") is not True:
        failures.append("comparator gate did not pass")
    return {
        "passed": not failures,
        "failures": failures,
        "warnings": report.get("warnings", []),
        "scenario": manifest.get("scenario"),
        "scenario_mode": manifest.get("scenario_mode"),
        "repeats": report.get("repeats"),
        "components": report.get("components"),
        "near_zero_metrics": report.get("near_zero_metrics", []),
        "policy": report.get("policy", manifest.get("policy")),
        "environment": manifest.get("environment"),
        "artifacts": digests,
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
