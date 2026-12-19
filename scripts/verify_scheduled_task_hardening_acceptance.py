#!/usr/bin/env python3
"""Verify the final scheduled-task-hardening acceptance manifest.

Fail-closed checks: every required scenario is present exactly once, every
scenario conclusion is PASS (therefore all P0 scenarios too), every scenario
evidence document is readable and matches its manifest digest/status, the
TASK-017 eleven-gate performance manifest and migration/rollback evidence
still pass, configuration inventory is checked, and no evidence document
leaks secret-shaped material. Run `--self-test` to prove rejection of FAILED,
ENV_BLOCKED, NOT_RUN, missing evidence, missing manifest, and secret leaks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

MANIFEST_VERSION = 1
SCENARIO = "scheduled-task-hardening-acceptance"
REQUIRED_SCENARIOS: tuple[str, ...] = (
    "S-01", "S-02", "S-03", "S-04", "S-05", "S-06", "S-07", "S-08",
    "S-09", "S-10", "S-11", "S-12", "S-13",
    "E-01", "E-02", "E-03", "E-04", "E-05", "E-06", "E-07",
    "B-01", "B-02",
)
P0_SCENARIOS: frozenset[str] = frozenset(
    {
        "S-01", "S-13", "S-02", "S-05", "S-06", "S-07", "S-11",
        "S-12", "E-01", "E-02", "E-04", "E-05", "E-07",
    }
)
ALLOWED_STATUSES = frozenset({"PASS", "FAILED", "ENV_BLOCKED", "NOT_RUN", "MISSING"})
REQUIRED_GATE_IDS: tuple[str, ...] = (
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
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "api_key", "apikey", "api-key", "password", "secret", "authorization",
        "access_token", "refresh_token", "chat_token", "credential_key",
        "api_token", "private_key", "client_secret",
    }
)
SECRET_VALUE_PLACEHOLDERS = frozenset({"", "***", "<redacted>", "redacted", "null", "none"})
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}"),
    re.compile(r"postgres(?:ql)?://[^:\s/@]+:(?!\*\*\*|<redacted>)[^@\s/]+@"),
    re.compile(r"redis://[^@\s/]*:(?!\*\*\*|<redacted>)[^@\s/]+@"),
)
REQUIRED_SELF_TEST_CASES = (
    "failed_status", "env_blocked_status", "not_run_status",
    "missing_evidence", "missing_manifest", "secret_leak", "s12_kind_mismatch",
    "s12_worker_task_mismatch",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _repo_path(root: Path, relative: Any, label: str, errors: list[str]) -> Path | None:
    if not isinstance(relative, str) or not relative.strip():
        errors.append(f"{label}: path missing")
        return None
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        errors.append(f"{label}: path must be repository-relative without ..")
        return None
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        errors.append(f"{label}: path escapes repository root")
        return None
    return resolved


def _manifest_path(manifest_dir: Path, relative: Any, label: str, errors: list[str]) -> Path | None:
    if not isinstance(relative, str) or not relative.strip():
        errors.append(f"{label}: evidence path missing")
        return None
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        errors.append(f"{label}: evidence path escapes manifest directory")
        return None
    resolved = (manifest_dir / candidate).resolve()
    try:
        resolved.relative_to(manifest_dir.resolve())
    except ValueError:
        errors.append(f"{label}: evidence path escapes manifest directory")
        return None
    return resolved


def _scan_text_for_secrets(text: str, label: str, errors: list[str]) -> None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            errors.append(f"{label}: secret-shaped material detected")


def _scan_json_secret_fields(value: Any, label: str, errors: list[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).strip().lower()
            if normalized in FORBIDDEN_SECRET_KEYS:
                if isinstance(item, str) and item.strip().lower() not in SECRET_VALUE_PLACEHOLDERS:
                    errors.append(f"{label}: forbidden secret field {key!r}")
                elif isinstance(item, (int, float)) and not isinstance(item, bool):
                    errors.append(f"{label}: forbidden secret field {key!r}")
            _scan_json_secret_fields(item, label, errors)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _scan_json_secret_fields(item, f"{label}[{index}]", errors)


def _load_evidence_json(path: Path, label: str, errors: list[str]) -> dict[str, Any] | None:
    if not path.is_file():
        errors.append(f"{label}: file missing: {path}")
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        errors.append(f"{label}: file unreadable")
        return None
    _scan_text_for_secrets(raw, label, errors)
    try:
        document = json.loads(raw)
    except ValueError:
        errors.append(f"{label}: invalid JSON")
        return None
    if not isinstance(document, dict):
        errors.append(f"{label}: evidence root must be an object")
        return None
    _scan_json_secret_fields(document, label, errors)
    return document


def _validate_junit(path: Path, label: str, errors: list[str]) -> tuple[int, int, int, int] | None:
    if not path.is_file():
        errors.append(f"{label}: JUnit XML missing")
        return None
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        errors.append(f"{label}: JUnit XML invalid")
        return None
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        errors.append(f"{label}: JUnit has no testsuite")
        return None
    tests = sum(int(float(s.attrib.get("tests", "0"))) for s in suites)
    failures = sum(int(float(s.attrib.get("failures", "0"))) for s in suites)
    errors_n = sum(int(float(s.attrib.get("errors", "0"))) for s in suites)
    skipped = sum(int(float(s.attrib.get("skipped", "0"))) for s in suites)
    if tests <= 0:
        errors.append(f"{label}: JUnit executed zero tests")
    if failures or errors_n or skipped:
        errors.append(f"{label}: JUnit has failures={failures} errors={errors_n} skipped={skipped}")
    return tests, failures, errors_n, skipped


def _migration_heads(root: Path) -> set[str] | None:
    versions = root / "migrations" / "versions"
    if not versions.is_dir():
        return None
    revisions: set[str] = set()
    downs: set[str] = set()
    for path in versions.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        revision = re.search(r'^revision\s*=\s*["\']([^"\']+)["\']', text, re.M)
        if revision is None:
            continue
        revisions.add(revision.group(1))
        down = re.search(r'^down_revision\s*=\s*["\']([^"\']+)["\']', text, re.M)
        if down is not None:
            downs.add(down.group(1))
    return revisions - downs


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_s12_execution_export(
    entry_name: str,
    entry: object,
    root: Path,
    errors: list[str],
) -> tuple[str, str] | None:
    prefix = f"scenario S-12: {entry_name}_export"
    if not isinstance(entry, Mapping):
        errors.append(f"{prefix} mapping required")
        return None
    execution_id = entry.get("execution_id")
    tool_call_id = entry.get("tool_call_id")
    if not isinstance(execution_id, str) or not execution_id.strip():
        errors.append(f"{prefix}.execution_id missing")
    if entry_name == "runtime":
        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
            errors.append(f"{prefix}.tool_call_id missing")
    elif tool_call_id is not None and (
        not isinstance(tool_call_id, str) or not tool_call_id.strip()
    ):
        errors.append(f"{prefix}.tool_call_id invalid")
    relative = entry.get("path")
    digest = entry.get("sha256")
    if not isinstance(relative, str) or not relative.strip():
        errors.append(f"{prefix}.path missing")
        return None
    if not isinstance(digest, str) or len(digest) != 64:
        errors.append(f"{prefix}.sha256 invalid")
        return None
    path = _repo_path(root, relative, f"{prefix}.path", errors)
    if path is None:
        return None
    if not path.is_file():
        errors.append(f"{prefix} file missing: {relative}")
        return None
    if _sha256(path) != digest:
        errors.append(f"{prefix} sha256 mismatch")
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        errors.append(f"{prefix} must be parseable JSON")
        return None
    if not isinstance(document, Mapping):
        errors.append(f"{prefix} root must be an object")
        return None
    execution = document.get("execution")
    actual_id = execution.get("id") if isinstance(execution, Mapping) else None
    if not isinstance(actual_id, str) or actual_id != execution_id:
        errors.append(f"{prefix} execution.id does not match evidence execution_id")
    expected_kind = "RUN" if entry_name == "runtime" else "TASK"
    actual_kind = execution.get("kind") if isinstance(execution, Mapping) else None
    if actual_kind != expected_kind:
        errors.append(f"{prefix} execution.kind must be {expected_kind}")
    failure_evidence = document.get("failure_evidence")
    failures = failure_evidence.get("failures") if isinstance(failure_evidence, Mapping) else None
    def _matched_failure(record: object) -> bool:
        if not isinstance(record, Mapping):
            return False
        if (
            record.get("error_code") != "SKILL_STDOUT_LIMIT"
            or record.get("output_truncated") is not True
        ):
            return False
        if (
            entry_name == "worker"
            and record.get("source") == "TASK_EVENT"
            and not record.get("tool_call_id")
            and str(record.get("task_id") or "") == str(execution_id or "")
        ):
            return True
        return bool(
            isinstance(tool_call_id, str)
            and tool_call_id.strip()
            and str(record.get("tool_call_id") or "") == tool_call_id
        )

    matched = isinstance(failures, list) and any(
        _matched_failure(record) for record in failures
    )
    if not matched:
        errors.append(
            f"{prefix} must contain SKILL_STDOUT_LIMIT with output_truncated=true "
            "linked to the entry execution/tool_call_id"
        )
    return (str(execution_id or ""), str(tool_call_id or ""))


def _validate_s12_evidence(evidence: Mapping[str, Any], manifest_dir: Path, errors: list[str]) -> None:
    exports = evidence.get("execution_exports")
    if not isinstance(exports, Mapping):
        errors.append("scenario S-12: evidence.execution_exports mapping required")
    else:
        runtime = _validate_s12_execution_export(
            "runtime", exports.get("runtime"), REPO_ROOT, errors
        )
        worker = _validate_s12_execution_export(
            "worker", exports.get("worker"), REPO_ROOT, errors
        )
        if runtime is not None and worker is not None:
            if runtime[0] == worker[0]:
                errors.append("scenario S-12: runtime and worker execution ids must differ")
            if runtime[1] and worker[1] and runtime[1] == worker[1]:
                errors.append("scenario S-12: runtime and worker tool_call_ids must differ")
    natural = evidence.get("natural_completion")
    if (
        not isinstance(natural, Mapping)
        or natural.get("exit_code") != 0
        or natural.get("completed") is not True
    ):
        errors.append(
            "scenario S-12: evidence.natural_completion must record completed exit_code=0"
        )
    forced = evidence.get("forced_termination")
    if (
        not isinstance(forced, Mapping)
        or forced.get("terminated_by_host") is not True
        or forced.get("output_registered") is not False
    ):
        errors.append(
            "scenario S-12: evidence.forced_termination must record host termination and no registration"
        )
    artifacts = evidence.get("artifacts")
    required_keys: set[tuple[str, str, str]] = set()
    if not isinstance(artifacts, list) or len(artifacts) < 2:
        errors.append("scenario S-12: evidence.artifacts must contain at least two required artifacts")
    else:
        for index, item in enumerate(artifacts):
            if not isinstance(item, Mapping):
                errors.append(f"scenario S-12: artifacts[{index}] invalid")
                continue
            if not isinstance(item.get("artifact_id"), str) or not item["artifact_id"].strip():
                errors.append(f"scenario S-12: artifacts[{index}].artifact_id missing")
            if not str(item.get("version") or "").strip():
                errors.append(f"scenario S-12: artifacts[{index}].version missing")
            checksum = item.get("checksum")
            if not isinstance(checksum, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", checksum) is None:
                errors.append(f"scenario S-12: artifacts[{index}].checksum invalid")
            if (
                isinstance(item.get("artifact_id"), str)
                and str(item.get("version") or "").strip()
                and isinstance(checksum, str)
            ):
                required_keys.add((item["artifact_id"], str(item["version"]), checksum))
    receipts = evidence.get("delivery_receipts")
    delivered: set[tuple[str, str, str]] = set()
    if not isinstance(receipts, list) or not receipts:
        errors.append("scenario S-12: evidence.delivery_receipts must be non-empty")
    else:
        for index, receipt in enumerate(receipts):
            if not isinstance(receipt, Mapping) or receipt.get("confirmed") is not True:
                errors.append(f"scenario S-12: delivery_receipts[{index}] must be confirmed")
                continue
            for key in ("artifact_id", "version", "checksum"):
                if not str(receipt.get(key) or "").strip():
                    errors.append(f"scenario S-12: delivery_receipts[{index}].{key} missing")
            key = (
                str(receipt.get("artifact_id") or ""),
                str(receipt.get("version") or ""),
                str(receipt.get("checksum") or ""),
            )
            if key not in required_keys:
                errors.append(
                    f"scenario S-12: delivery_receipts[{index}] does not match a required artifact"
                )
            delivered.add(key)
    if required_keys and delivered != required_keys:
        errors.append("scenario S-12: confirmed deliveries do not cover all required artifacts")
    remediation = evidence.get("remediation")
    if (
        not isinstance(remediation, Mapping)
        or not isinstance(remediation.get("before"), Mapping)
        or not isinstance(remediation.get("partial"), Mapping)
        or not isinstance(remediation.get("after"), Mapping)
        or remediation["before"].get("pending") is not True
        or remediation["partial"].get("pending") is not True
        or remediation["after"].get("pending") is not False
    ):
        errors.append(
            "scenario S-12: evidence.remediation requires before/partial pending=true and after pending=false"
        )
    else:
        partial_delivered = remediation["partial"].get("delivered")
        if not isinstance(partial_delivered, list) or not partial_delivered:
            errors.append("scenario S-12: remediation.partial.delivered must be a non-empty list")
        else:
            partial_keys: set[tuple[str, str, str]] = set()
            for item in partial_delivered:
                if isinstance(item, Mapping):
                    partial_keys.add(
                        (
                            str(item.get("artifact_id") or ""),
                            str(item.get("version") or ""),
                            str(item.get("checksum") or ""),
                        )
                    )
            if not partial_keys or not partial_keys < required_keys:
                errors.append(
                    "scenario S-12: remediation.partial must cover a proper non-empty subset "
                    "of required artifacts"
                )


def _validate_scenario_evidence(
    scenario_id: str, entry: Mapping[str, Any], manifest_dir: Path, errors: list[str]
) -> None:
    relative = entry.get("evidence")
    path = _manifest_path(manifest_dir, relative, f"scenario {scenario_id}.evidence", errors)
    if path is None:
        return
    expected_digest = entry.get("evidence_sha256")
    if not isinstance(expected_digest, str) or len(expected_digest) != 64 or not path.is_file():
        if path.is_file():
            errors.append(f"scenario {scenario_id}: evidence_sha256 invalid")
    elif _sha256(path) != expected_digest:
        errors.append(f"scenario {scenario_id}: evidence sha256 mismatch")
    document = _load_evidence_json(path, f"scenario {scenario_id} evidence", errors)
    if document is None:
        return
    if document.get("scenario_id") != scenario_id:
        errors.append(f"scenario {scenario_id}: evidence scenario_id mismatch")
    if document.get("status") != "PASS":
        errors.append(f"scenario {scenario_id}: evidence status must be PASS")
    if document.get("status") != entry.get("status"):
        errors.append(f"scenario {scenario_id}: evidence status differs from manifest")
    if not isinstance(document.get("executed_at"), str) or not document["executed_at"].strip():
        errors.append(f"scenario {scenario_id}: evidence executed_at missing")
    if not isinstance(document.get("summary"), str) or not document["summary"].strip():
        errors.append(f"scenario {scenario_id}: evidence summary missing")
    steps = document.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append(f"scenario {scenario_id}: evidence steps missing")
    else:
        for index, step in enumerate(steps):
            if not isinstance(step, Mapping):
                errors.append(f"scenario {scenario_id}: step[{index}] invalid")
                continue
            if not isinstance(step.get("action"), str) or not step["action"].strip():
                errors.append(f"scenario {scenario_id}: step[{index}] action missing")
            if not isinstance(step.get("observation"), str) or not step["observation"].strip():
                errors.append(f"scenario {scenario_id}: step[{index}] observation missing")
    evidence = document.get("evidence")
    if not isinstance(evidence, Mapping) or not evidence:
        errors.append(f"scenario {scenario_id}: evidence body missing")
    else:
        required_true: dict[str, tuple[str, ...]] = {
            "S-01": (
                "schedule_reused_without_recreate",
                "natural_second_trigger_after_key_rotation",
                "weight_change_fire_success",
                "summary_model_called",
            ),
            "S-13": (
                "independent_no_summary_model",
                "summary_model_absent",
                "key_rotation_natural_next_fire",
                "weight_change_no_false_conflict",
            ),
            "S-12": (
                "runtime_execution_observed",
                "worker_execution_observed",
                "natural_completion_observed",
                "forced_termination_observed",
                "unlisted_output_not_registered",
                "media_and_path_delivery_blocked",
                "confirmed_delivery_receipts",
                "multi_artifact_remediation_state",
                "export_package_verified",
            ),
        }
        for field in required_true.get(scenario_id, ()):
            if evidence.get(field) is not True:
                errors.append(f"scenario {scenario_id}: evidence.{field} must be true")
        if scenario_id == "S-12":
            _validate_s12_evidence(evidence, manifest_dir, errors)
    artifacts = document.get("artifacts", [])
    if artifacts is not None:
        if not isinstance(artifacts, list):
            errors.append(f"scenario {scenario_id}: artifacts must be a list")
        else:
            for index, relative_artifact in enumerate(artifacts):
                artifact = _repo_path(
                    REPO_ROOT, relative_artifact, f"scenario {scenario_id}.artifacts[{index}]", errors
                )
                if artifact is not None and not artifact.is_file():
                    errors.append(f"scenario {scenario_id}: artifact missing: {relative_artifact}")


def _validate_performance_gate(manifest: Mapping[str, Any], errors: list[str]) -> None:
    gate = manifest.get("performance_gate")
    if not isinstance(gate, Mapping):
        errors.append("performance_gate missing")
        return
    if gate.get("status") != "PASS":
        errors.append("performance_gate.status must be PASS")
    gate_manifest = _repo_path(REPO_ROOT, gate.get("manifest"), "performance_gate.manifest", errors)
    verifier = _repo_path(REPO_ROOT, gate.get("verifier"), "performance_gate.verifier", errors)
    evidence_path = _repo_path(REPO_ROOT, gate.get("evidence"), "performance_gate.evidence", errors)
    migration_path = _repo_path(
        REPO_ROOT, gate.get("migration_evidence"), "performance_gate.migration_evidence", errors
    )
    junit_path = _repo_path(REPO_ROOT, gate.get("junit"), "performance_gate.junit", errors)
    if gate_manifest is None or verifier is None or not verifier.is_file() or not gate_manifest.is_file():
        errors.append("performance_gate manifest/verifier missing")
    else:
        try:
            completed = subprocess.run(
                [sys.executable, str(verifier), "--manifest", str(gate_manifest)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            errors.append("performance_gate verifier execution failed")
        else:
            if completed.returncode != 0:
                errors.append(f"performance_gate verifier failed: exit={completed.returncode}")
            else:
                try:
                    payload = json.loads(completed.stdout.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    payload = None
                if not isinstance(payload, Mapping) or payload.get("status") != "PASSED":
                    errors.append("performance_gate verifier output not PASSED")
                elif tuple(payload.get("gates") or ()) != REQUIRED_GATE_IDS:
                    errors.append("performance_gate verifier gate list mismatch")
    if evidence_path is not None:
        evidence = _load_evidence_json(evidence_path, "performance_gate.evidence", errors)
        if evidence is not None:
            if evidence.get("collection_origin") != "real" or evidence.get("synthetic") is not False:
                errors.append("performance gate evidence must be real non-synthetic")
            if evidence.get("task") != "TASK-017":
                errors.append("performance gate evidence task mismatch")
            gate_verifier = evidence.get("gate_verifier")
            if not isinstance(gate_verifier, Mapping) or gate_verifier.get("status") != "PASSED":
                errors.append("performance gate evidence verifier status not PASSED")
            elif tuple(gate_verifier.get("gates") or ()) != REQUIRED_GATE_IDS:
                errors.append("performance gate evidence gate list mismatch")
            if gate.get("manifest") != evidence.get("manifest"):
                errors.append("performance gate evidence manifest path mismatch")
    if migration_path is not None:
        migration = _load_evidence_json(migration_path, "performance_gate.migration_evidence", errors)
        if migration is not None:
            if migration.get("collection_origin") != "real" or migration.get("synthetic") is not False:
                errors.append("migration evidence must be real non-synthetic")
            if migration.get("passed") is not True or migration.get("failures"):
                errors.append("migration evidence not passed")
            steps = migration.get("steps")
            if not isinstance(steps, list) or len(steps) < 4 or any(
                not isinstance(step, Mapping) or step.get("returncode") != 0 for step in steps
            ):
                errors.append("migration evidence steps incomplete/failed")
            else:
                heads = _migration_heads(REPO_ROOT)
                last_schema = steps[-1].get("schema")
                evidence_version = (
                    str(last_schema.get("version") or "")
                    if isinstance(last_schema, Mapping)
                    else ""
                )
                if heads is None:
                    errors.append("current migration chain missing for revision verification")
                elif evidence_version not in heads:
                    errors.append(
                        "migration evidence final revision "
                        f"{evidence_version!r} does not match current alembic head {sorted(heads)!r}"
                    )
    if junit_path is not None:
        _validate_junit(junit_path, "performance_gate.junit", errors)


def _validate_configuration_inventory(manifest: Mapping[str, Any], errors: list[str]) -> None:
    inventory = manifest.get("configuration_inventory")
    if not isinstance(inventory, Mapping):
        errors.append("configuration_inventory missing")
        return
    if inventory.get("status") != "PASS":
        errors.append("configuration_inventory.status must be PASS")
    catalog = _repo_path(REPO_ROOT, inventory.get("catalog"), "configuration_inventory.catalog", errors)
    document = _repo_path(REPO_ROOT, inventory.get("doc"), "configuration_inventory.doc", errors)
    evidence_path = _repo_path(
        REPO_ROOT, inventory.get("evidence"), "configuration_inventory.evidence", errors
    )
    if catalog is None or not catalog.is_file():
        errors.append("configuration inventory catalog missing")
    if document is None or not document.is_file():
        errors.append("configuration inventory document missing")
    if evidence_path is not None:
        evidence = _load_evidence_json(
            evidence_path, "configuration_inventory.evidence", errors
        )
        if evidence is not None:
            if evidence.get("status") != "PASS" or evidence.get("pytest_exit") != 0:
                errors.append("configuration inventory evidence not PASS")
            counts = evidence.get("counts")
            if not isinstance(counts, Mapping) or int(counts.get("failed", 1)) != 0:
                errors.append("configuration inventory counts invalid")


def _validate_self_test_evidence(manifest: Mapping[str, Any], errors: list[str]) -> None:
    self_test = manifest.get("negative_self_test")
    if not isinstance(self_test, Mapping):
        errors.append("negative_self_test missing")
        return
    if self_test.get("status") != "PASSED":
        errors.append("negative_self_test.status must be PASSED")
    evidence_path = _repo_path(
        REPO_ROOT, self_test.get("evidence"), "negative_self_test.evidence", errors
    )
    if evidence_path is not None:
        evidence = _load_evidence_json(evidence_path, "negative_self_test.evidence", errors)
        if evidence is not None:
            if evidence.get("status") != "PASSED":
                errors.append("negative self-test evidence not PASSED")
            cases = evidence.get("cases")
            if not isinstance(cases, list):
                errors.append("negative self-test cases missing")
            else:
                names = {case.get("case") for case in cases if isinstance(case, Mapping)}
                missing = [name for name in REQUIRED_SELF_TEST_CASES if name not in names]
                if missing:
                    errors.append(f"negative self-test cases missing: {missing}")
                for case in cases:
                    if not isinstance(case, Mapping):
                        errors.append("negative self-test case invalid")
                        continue
                    if case.get("case") == "positive_baseline":
                        if case.get("rejected") is not False:
                            errors.append("prototype baseline self-test case should pass")
                    elif case.get("rejected") is not True:
                        errors.append("negative self-test case not rejected")


def validate_manifest(manifest_path: Path) -> tuple[list[str], dict[str, Any] | None]:
    if not manifest_path.is_file():
        return [f"manifest missing: {manifest_path}"], None
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except OSError:
        return ["manifest unreadable"], None
    errors: list[str] = []
    _scan_text_for_secrets(raw, "manifest", errors)
    try:
        manifest = json.loads(raw)
    except ValueError:
        return ["manifest invalid JSON"], None
    if not isinstance(manifest, dict):
        return ["manifest root must be an object"], None
    _scan_json_secret_fields(manifest, "manifest", errors)
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        errors.append("manifest_version unsupported")
    if manifest.get("scenario") != SCENARIO:
        errors.append(f"manifest.scenario must be {SCENARIO}")
    if manifest.get("collection_origin") != "real":
        errors.append("manifest.collection_origin must be real")
    if not isinstance(manifest.get("captured_at"), str) or not manifest["captured_at"].strip():
        errors.append("manifest.captured_at missing")
    environment = manifest.get("environment")
    if not isinstance(environment, Mapping) or not environment:
        errors.append("manifest.environment missing")
    else:
        for key in ("name", "postgres", "redis", "models"):
            if not isinstance(environment.get(key), str) or not environment[key].strip():
                errors.append(f"manifest.environment.{key} missing")

    manifest_dir = manifest_path.resolve().parent
    entries = manifest.get("scenarios")
    seen: set[str] = set()
    if not isinstance(entries, list):
        errors.append("manifest.scenarios must be a list")
        entries = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            errors.append(f"scenarios[{index}] invalid")
            continue
        scenario_id = entry.get("id")
        if not isinstance(scenario_id, str) or scenario_id not in REQUIRED_SCENARIOS:
            errors.append(f"unexpected scenario: {scenario_id}")
            continue
        if scenario_id in seen:
            errors.append(f"duplicate scenario: {scenario_id}")
            continue
        seen.add(scenario_id)
        if scenario_id in P0_SCENARIOS and entry.get("priority") != "P0":
            errors.append(f"scenario {scenario_id}: priority must be P0")
        if scenario_id not in P0_SCENARIOS and entry.get("priority") != "P1":
            errors.append(f"scenario {scenario_id}: priority must be P1")
        if not isinstance(entry.get("title"), str) or not entry["title"].strip():
            errors.append(f"scenario {scenario_id}: title missing")
        status = entry.get("status")
        if status not in ALLOWED_STATUSES:
            errors.append(f"scenario {scenario_id}: invalid status {status!r}")
        elif status != "PASS":
            label = "P0 scenario" if scenario_id in P0_SCENARIOS else "scenario"
            errors.append(f"{label} {scenario_id}: status {status} blocks acceptance")
        if not isinstance(entry.get("executed_at"), str) or not entry["executed_at"].strip():
            errors.append(f"scenario {scenario_id}: executed_at missing")
        if not isinstance(entry.get("summary"), str) or not entry["summary"].strip():
            errors.append(f"scenario {scenario_id}: summary missing")
        _validate_scenario_evidence(scenario_id, entry, manifest_dir, errors)
    missing = [scenario_id for scenario_id in REQUIRED_SCENARIOS if scenario_id not in seen]
    for scenario_id in missing:
        errors.append(f"required scenario missing: {scenario_id}")
    p0_missing = [scenario_id for scenario_id in sorted(P0_SCENARIOS) if scenario_id not in seen]
    for scenario_id in p0_missing:
        errors.append(f"required P0 scenario missing: {scenario_id}")

    _validate_performance_gate(manifest, errors)
    _validate_configuration_inventory(manifest, errors)
    _validate_self_test_evidence(manifest, errors)
    return errors, manifest


def _run_acceptance_verifier(manifest_path: Path) -> tuple[bool, list[str]]:
    errors, _manifest = validate_manifest(manifest_path)
    return not errors, errors


def _self_test() -> int:
    global REPO_ROOT
    original_root = REPO_ROOT
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="muad-acceptance-selftest-") as tmp:
        root = Path(tmp).resolve()
        REPO_ROOT = root
        try:
            (root / "docs").mkdir(parents=True)
            (root / "migrations/versions").mkdir(parents=True)
            (root / "migrations/versions/0070_self_test.py").write_text(
                'revision = "0070"\ndown_revision = "0069"\n', encoding="utf-8"
            )
            (root / "docs/configuration-inventory.csv").write_text("path\n", encoding="utf-8")
            (root / "docs/configuration-inventory.md").write_text("# inventory\n", encoding="utf-8")
            (root / "scripts").mkdir(parents=True)
            gate_verifier = root / "scripts/verify_gate_stub.py"
            gate_verifier.write_text(
                "import json\nprint(json.dumps({'status':'PASSED','gates':"
                + repr(list(REQUIRED_GATE_IDS)).replace("'", '"')
                + "}))\n",
                encoding="utf-8",
            )
            baseline = root / ".code-flow/baseline/scheduled-task-hardening-gate-manifest.json"
            baseline.parent.mkdir(parents=True)
            baseline.write_text("{}", encoding="utf-8")
            evidence_dir = root / ".code-flow/evidence"
            evidence_dir.mkdir(parents=True)
            gate_evidence = evidence_dir / "task-017-performance-gate-evidence.json"
            gate_evidence.write_text(
                json.dumps(
                    {
                        "collection_origin": "real",
                        "synthetic": False,
                        "task": "TASK-017",
                        "manifest": ".code-flow/baseline/scheduled-task-hardening-gate-manifest.json",
                        "gate_verifier": {"status": "PASSED", "gates": list(REQUIRED_GATE_IDS)},
                    }
                ),
                encoding="utf-8",
            )
            migration_evidence = evidence_dir / "task-017-migration-rollback.json"
            migration_evidence.write_text(
                json.dumps(
                    {
                        "collection_origin": "real",
                        "synthetic": False,
                        "passed": True,
                        "failures": [],
                        "steps": [
                            {"step": "step-0", "returncode": 0, "schema": {"version": "0069"}},
                            {"step": "step-1", "returncode": 0, "schema": {"version": "0070"}},
                            {"step": "step-2", "returncode": 0, "schema": {"version": "0069"}},
                            {"step": "step-3", "returncode": 0, "schema": {"version": "0070"}},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            junit = evidence_dir / "task-017-gate-junit.xml"
            junit.write_text(
                '<testsuite name="gate" tests="1" failures="0" errors="0" skipped="0"/>',
                encoding="utf-8",
            )
            config_evidence = evidence_dir / "task-018-config-inventory-check.json"
            config_evidence.write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "pytest_exit": 0,
                        "counts": {"executed": 2, "failed": 0, "skipped": 0},
                    }
                ),
                encoding="utf-8",
            )
            self_test_log = evidence_dir / "task-018-verifier-self-test.json"
            self_test_log.write_text(
                json.dumps(
                    {
                        "status": "PASSED",
                        "cases": [{"case": name, "rejected": True} for name in REQUIRED_SELF_TEST_CASES],
                    }
                ),
                encoding="utf-8",
            )
            (evidence_dir / "scenarios").mkdir()

            def make_evidence(
                scenario_id: str, *, status: str = "PASS", secret: bool = False
            ) -> dict[str, Any]:
                evidence: dict[str, Any] = {"scenario": scenario_id, "checks": ["executed"]}
                if scenario_id == "S-01":
                    evidence.update(
                        {
                            "schedule_reused_without_recreate": True,
                            "natural_second_trigger_after_key_rotation": True,
                            "weight_change_fire_success": True,
                            "summary_model_called": True,
                        }
                    )
                if scenario_id == "S-13":
                    evidence.update(
                        {
                            "independent_no_summary_model": True,
                            "summary_model_absent": True,
                            "key_rotation_natural_next_fire": True,
                            "weight_change_no_false_conflict": True,
                        }
                    )
                if scenario_id == "S-12":
                    artifact_a = {
                        "artifact_id": "art-1",
                        "version": "1",
                        "checksum": "sha256:" + "a" * 64,
                    }
                    artifact_b = {
                        "artifact_id": "art-2",
                        "version": "1",
                        "checksum": "sha256:" + "b" * 64,
                    }
                    execution_exports = {}
                    for entry_name, execution_id, tool_call_id, execution_kind in (
                        ("runtime", "task-runtime-1", "call-skill-runtime", "RUN"),
                        ("worker", "task-worker-1", None, "TASK"),
                    ):
                        relative = f".code-flow/evidence/S-12-{entry_name}-export.json"
                        export_path = root / relative
                        failure = (
                            {
                                "tool_call_id": tool_call_id,
                                "error_code": "SKILL_STDOUT_LIMIT",
                                "output_truncated": True,
                            }
                            if tool_call_id is not None
                            else {
                                "source": "TASK_EVENT",
                                "task_id": execution_id,
                                "error_code": "SKILL_STDOUT_LIMIT",
                                "output_truncated": True,
                            }
                        )
                        export_path.write_text(
                            json.dumps(
                                {
                                    "execution": {"id": execution_id, "kind": execution_kind},
                                    "failure_evidence": {"failures": [failure]},
                                }
                            ),
                            encoding="utf-8",
                        )
                        export_entry = {
                            "execution_id": execution_id,
                            "path": relative,
                            "sha256": _sha256(export_path),
                        }
                        if tool_call_id is not None:
                            export_entry["tool_call_id"] = tool_call_id
                        execution_exports[entry_name] = export_entry
                    evidence.update(
                        {
                            "runtime_execution_observed": True,
                            "worker_execution_observed": True,
                            "natural_completion_observed": True,
                            "forced_termination_observed": True,
                            "unlisted_output_not_registered": True,
                            "media_and_path_delivery_blocked": True,
                            "confirmed_delivery_receipts": True,
                            "multi_artifact_remediation_state": True,
                            "export_package_verified": True,
                            "execution_exports": execution_exports,
                            "natural_completion": {"exit_code": 0, "completed": True},
                            "forced_termination": {
                                "terminated_by_host": True,
                                "output_registered": False,
                            },
                            "artifacts": [artifact_a, artifact_b],
                            "delivery_receipts": [
                                {**artifact_a, "confirmed": True},
                                {**artifact_b, "confirmed": True},
                            ],
                            "remediation": {
                                "before": {"pending": True},
                                "before_partial": {"pending": True},
                                "partial": {
                                    "pending": True,
                                    "delivered": [artifact_a],
                                },
                                "after": {"pending": False},
                            },
                        }
                    )
                if secret:
                    evidence["api_key"] = "sk-" + "self-test-placeholder-123456"
                return {
                    "scenario_id": scenario_id,
                    "status": status,
                    "executed_at": "2026-12-19T00:00:00Z",
                    "summary": f"{scenario_id} executed",
                    "steps": [{"action": "execute scenario", "observation": "all checks passed"}],
                    "evidence": evidence,
                }

            def make_manifest(
                *,
                status_override: dict[str, str] | None = None,
                missing_evidence_scenario: str | None = None,
                secret_scenario: str | None = None,
            ) -> dict[str, Any]:
                scenarios = []
                for scenario_id in REQUIRED_SCENARIOS:
                    status = (status_override or {}).get(scenario_id, "PASS")
                    doc = make_evidence(
                        scenario_id, status=status, secret=scenario_id == secret_scenario
                    )
                    relative = f"scenarios/{scenario_id}.json"
                    if scenario_id != missing_evidence_scenario:
                        path = evidence_dir / relative
                        path.write_text(json.dumps(doc), encoding="utf-8")
                        digest = _sha256(path)
                    else:
                        digest = "0" * 64
                    scenarios.append(
                        {
                            "id": scenario_id,
                            "title": f"{scenario_id} acceptance",
                            "priority": "P0" if scenario_id in P0_SCENARIOS else "P1",
                            "status": status,
                            "executed_at": "2026-12-19T00:00:00Z",
                            "summary": f"{scenario_id} executed",
                            "evidence": relative,
                            "evidence_sha256": digest,
                        }
                    )
                return {
                    "manifest_version": MANIFEST_VERSION,
                    "collection_origin": "real",
                    "scenario": SCENARIO,
                    "captured_at": "2026-12-19T00:00:00Z",
                    "environment": {
                        "name": "self-test",
                        "postgres": "15.18",
                        "redis": "6.2.20",
                        "models": "stub",
                    },
                    "scenarios": scenarios,
                    "performance_gate": {
                        "status": "PASS",
                        "manifest": ".code-flow/baseline/scheduled-task-hardening-gate-manifest.json",
                        "verifier": "scripts/verify_gate_stub.py",
                        "evidence": ".code-flow/evidence/task-017-performance-gate-evidence.json",
                        "migration_evidence": ".code-flow/evidence/task-017-migration-rollback.json",
                        "junit": ".code-flow/evidence/task-017-gate-junit.xml",
                    },
                    "configuration_inventory": {
                        "status": "PASS",
                        "catalog": "docs/configuration-inventory.csv",
                        "doc": "docs/configuration-inventory.md",
                        "evidence": ".code-flow/evidence/task-018-config-inventory-check.json",
                    },
                    "negative_self_test": {
                        "status": "PASSED",
                        "evidence": ".code-flow/evidence/task-018-verifier-self-test.json",
                    },
                }

            manifest_path = evidence_dir / "manifest.json"
            base = make_manifest()
            manifest_path.write_text(json.dumps(base), encoding="utf-8")
            ok, base_errors = _run_acceptance_verifier(manifest_path)
            results.append({"case": "positive_baseline", "rejected": not ok, "expected_pass": True})
            if not ok:
                errors = [f"self-test positive baseline failed: {base_errors}"]
                print(json.dumps({"status": "FAILED", "errors": errors, "cases": results}))
                return 1

            def negative(case: str, mutate: Any) -> list[str]:
                failures: list[str] = []
                m = json.loads(json.dumps(base))
                mutate(m)
                manifest_path.write_text(json.dumps(m), encoding="utf-8")
                passed, errs = _run_acceptance_verifier(manifest_path)
                rejected = not passed
                results.append({"case": case, "rejected": rejected, "errors": errs[:3]})
                if not rejected:
                    failures.append(f"self-test case not rejected: {case}")
                return failures

            failures: list[str] = []
            failures += negative(
                "failed_status",
                lambda m: m["scenarios"][0].update({"status": "FAILED"}),
            )
            failures += negative(
                "env_blocked_status",
                lambda m: m["scenarios"][1].update({"status": "ENV_BLOCKED"}),
            )
            failures += negative(
                "not_run_status",
                lambda m: m["scenarios"][2].update({"status": "NOT_RUN"}),
            )
            failures += negative(
                "missing_evidence",
                lambda m: m["scenarios"][3].update({"evidence": "scenarios/does-not-exist.json"}),
            )
            # missing manifest is checked directly
            passed_missing, errs_missing = _run_acceptance_verifier(evidence_dir / "missing-manifest.json")
            results.append(
                {
                    "case": "missing_manifest",
                    "rejected": not passed_missing,
                    "errors": errs_missing[:3],
                }
            )
            if passed_missing:
                failures.append("self-test case not rejected: missing_manifest")

            # secret leak: fresh scenario evidence document and matching digest
            def inject_secret(m: dict[str, Any]) -> None:
                scenario_id = "S-02"
                doc = make_evidence(scenario_id, secret=True)
                path = evidence_dir / "scenarios/S-02.json"
                path.write_text(json.dumps(doc), encoding="utf-8")
                for entry in m["scenarios"]:
                    if entry["id"] == scenario_id:
                        entry["evidence"] = "scenarios/S-02.json"
                        entry["evidence_sha256"] = _sha256(path)

            def mutate_s12_kind(m: dict[str, Any]) -> None:
                doc = make_evidence("S-12")
                export_path = evidence_dir / "S-12-runtime-export.json"
                export_doc = json.loads(export_path.read_text(encoding="utf-8"))
                export_doc["execution"]["kind"] = "TASK"
                export_path.write_text(json.dumps(export_doc), encoding="utf-8")
                doc["evidence"]["execution_exports"]["runtime"]["sha256"] = _sha256(export_path)
                scenario_path = evidence_dir / "scenarios/S-12.json"
                scenario_path.write_text(json.dumps(doc), encoding="utf-8")
                for entry in m["scenarios"]:
                    if entry["id"] == "S-12":
                        entry["evidence"] = "scenarios/S-12.json"
                        entry["evidence_sha256"] = _sha256(scenario_path)

            def mutate_s12_worker_task(m: dict[str, Any]) -> None:
                doc = make_evidence("S-12")
                export_path = evidence_dir / "S-12-worker-export.json"
                export_doc = json.loads(export_path.read_text(encoding="utf-8"))
                export_doc["failure_evidence"]["failures"][0]["task_id"] = "task-other"
                export_path.write_text(json.dumps(export_doc), encoding="utf-8")
                doc["evidence"]["execution_exports"]["worker"]["sha256"] = _sha256(export_path)
                scenario_path = evidence_dir / "scenarios/S-12.json"
                scenario_path.write_text(json.dumps(doc), encoding="utf-8")
                for entry in m["scenarios"]:
                    if entry["id"] == "S-12":
                        entry["evidence"] = "scenarios/S-12.json"
                        entry["evidence_sha256"] = _sha256(scenario_path)

            failures += negative("s12_kind_mismatch", mutate_s12_kind)
            failures += negative("s12_worker_task_mismatch", mutate_s12_worker_task)
            failures += negative("secret_leak", inject_secret)
            status = "FAILED" if failures else "PASSED"
            summary = {"status": status, "cases": results, "errors": failures}
            print(json.dumps(summary, ensure_ascii=False))
            return 1 if failures else 0
        finally:
            REPO_ROOT = original_root


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--manifest", type=Path, help="acceptance manifest JSON path")
    group.add_argument("--self-test", action="store_true", help="run built-in negative self-tests")
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    errors, manifest = validate_manifest(args.manifest)
    if errors:
        print(json.dumps({"status": "FAILED", "errors": errors}, ensure_ascii=False))
        return 1
    assert manifest is not None
    print(
        json.dumps(
            {
                "status": "PASSED",
                "scenarios": len(manifest.get("scenarios", [])),
                "p0": len(P0_SCENARIOS),
                "performance_gates": list(REQUIRED_GATE_IDS),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
