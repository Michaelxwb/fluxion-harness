#!/usr/bin/env python3
"""FEAT-21 long-IO Skill mixed-load capacity harness (TASK-019).

Runs a real four-unit isolated stack (real PostgreSQL/Redis/HTTP/uvicorn processes)
through an N-ladder of concurrent Sync long-IO Skills plus streaming chat runs.
The Skill performs a controlled HTTP download + upload, a large workspace file
write/read, sleeps past the inline grace, and registers a large output.
The report records CPU/RSS (unit processes + Skill children), event-loop lag,
DB pool/commit, Redis commands, Skill wait/start/execution/finalization phases,
output registration counters/bytes/latency, admission/first-delta/final timings,
queue/slots, dependency/import records and low-cardinality label audit.

No production path is mocked: only the model endpoint is the repository's real
HTTP protocol probe (same as every acceptance stack).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import yaml

if TYPE_CHECKING:
    from scripts.capacity.diag import Sample
    from tests.acceptance.capacity.delivery_harness import ChatSession, SeededDelivery
    from tests.acceptance.capacity.stack import CapacityStack

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DEFAULT_PROFILE_PATH = ROOT / "tests/capacity/profiles/long-io-skill-mixed.example.yml"
STACK_PROFILE_PATH = ROOT / "tests/capacity/profiles/long-io-skill-mixed.stack.yml"
RUNTIME_EXECUTION_CONCURRENCY = 16
CHAT_PROBE_KEY = "sk-capacity-longio-chat"
SCHEMA_VERSION = 1
PROFILE_KEYS = {"name", "ladder", "skill", "chat", "run_timeout_sec"}
SKILL_KEYS = {
    "sleep_sec",
    "download_bytes",
    "upload_bytes",
    "workspace_file_bytes",
    "output_bytes",
}
CHAT_KEYS = {"runs_per_step", "latency_ms", "chunk_interval_ms", "deltas"}
_TERMINAL_EVENTS = ("run.terminal", "run.error")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+\S+|-----BEGIN .*PRIVATE KEY-----)")
_FORBIDDEN_LABEL_NAMES = frozenset(
    {
        "run_id",
        "conversation_id",
        "tenant_id",
        "user_id",
        "agent_id",
        "tool_call_id",
        "operation_id",
        "artifact_id",
        "url",
        "body",
        "text",
        "content",
        "secret",
        "token",
        "api_key",
        "password",
        "credential",
    }
)


class ProfileError(ValueError):
    """Harness profile or measurement contract violation."""


@dataclass(frozen=True, slots=True)
class LongIoProfile:
    name: str
    ladder: tuple[int, ...]
    sleep_sec: float
    download_bytes: int
    upload_bytes: int
    workspace_file_bytes: int
    output_bytes: int
    chat_runs_per_step: int
    chat_latency_ms: int
    chat_chunk_interval_ms: int
    chat_deltas: int
    run_timeout_sec: float

    def public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ladder": list(self.ladder),
            "skill": {
                "sleep_sec": self.sleep_sec,
                "download_bytes": self.download_bytes,
                "upload_bytes": self.upload_bytes,
                "workspace_file_bytes": self.workspace_file_bytes,
                "output_bytes": self.output_bytes,
            },
            "chat": {
                "runs_per_step": self.chat_runs_per_step,
                "latency_ms": self.chat_latency_ms,
                "chunk_interval_ms": self.chat_chunk_interval_ms,
                "deltas": self.chat_deltas,
            },
            "run_timeout_sec": self.run_timeout_sec,
        }


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ProfileError(f"{name} must be a positive integer")
    return value


def _positive_number(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ProfileError(f"{name} must be a positive finite number")
    return float(value)


def _profile_section(raw: object, name: str, allowed: set[str]) -> Mapping[str, object]:
    if not isinstance(raw, Mapping):
        raise ProfileError(f"{name} must be a mapping")
    unknown = set(raw) - allowed
    missing = allowed - set(raw)
    if unknown:
        raise ProfileError(f"unknown {name} field(s): {', '.join(sorted(map(str, unknown)))}")
    if missing:
        raise ProfileError(f"missing {name} field(s): {', '.join(sorted(missing))}")
    return raw


def _ladder(raw: object) -> tuple[int, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ProfileError("ladder must be a non-empty sequence of positive integers")
    steps = tuple(_positive_int(item, "ladder[]") for item in raw)
    if not steps or any(right <= left for left, right in zip(steps, steps[1:], strict=False)):
        raise ProfileError("ladder must be non-empty and strictly increasing")
    return steps


def parse_profile(document: object) -> LongIoProfile:
    document = _profile_section(document, "profile", PROFILE_KEYS)
    name = document["name"]
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        raise ProfileError("name must be a non-empty string of at most 128 characters")
    ladder = _ladder(document["ladder"])
    skill_raw = _profile_section(document["skill"], "skill", SKILL_KEYS)
    chat_raw = _profile_section(document["chat"], "chat", CHAT_KEYS)
    deltas_raw = chat_raw["deltas"]
    if type(deltas_raw) is not int or deltas_raw < 1 or deltas_raw > 64:
        raise ProfileError("chat.deltas must be an integer in 1..64")
    sleep_sec = _positive_number(skill_raw["sleep_sec"], "skill.sleep_sec")
    run_timeout_sec = _positive_number(document["run_timeout_sec"], "run_timeout_sec")
    if run_timeout_sec <= sleep_sec:
        raise ProfileError("run_timeout_sec must exceed skill.sleep_sec")
    return LongIoProfile(
        name=name.strip(),
        ladder=ladder,
        sleep_sec=sleep_sec,
        download_bytes=_positive_int(skill_raw["download_bytes"], "skill.download_bytes"),
        upload_bytes=_positive_int(skill_raw["upload_bytes"], "skill.upload_bytes"),
        workspace_file_bytes=_positive_int(
            skill_raw["workspace_file_bytes"], "skill.workspace_file_bytes"
        ),
        output_bytes=_positive_int(skill_raw["output_bytes"], "skill.output_bytes"),
        chat_runs_per_step=_positive_int(chat_raw["runs_per_step"], "chat.runs_per_step"),
        chat_latency_ms=_positive_int(chat_raw["latency_ms"], "chat.latency_ms"),
        chat_chunk_interval_ms=_positive_int(
            chat_raw["chunk_interval_ms"], "chat.chunk_interval_ms"
        ),
        chat_deltas=deltas_raw,
        run_timeout_sec=run_timeout_sec,
    )


def load_profile(path: Path) -> tuple[LongIoProfile, str]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProfileError(f"unable to read profile {path}: {type(exc).__name__}") from exc
    profile = parse_profile(document)
    canonical = json.dumps(profile.public_dict(), sort_keys=True, separators=(",", ":"))
    return profile, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_skill_script() -> str:
    """Fixture Skill: real HTTP download/upload, workspace large file, output file."""
    return (
        "import hashlib, json, os, sys, time, urllib.request\n"
        "from pathlib import Path\n"
        "payload = json.load(sys.stdin)\n"
        "probe = payload.get('probe') or {}\n"
        "sleep_sec = float(payload.get('sleep_sec', 0))\n"
        "downloaded = 0\n"
        "if probe.get('download_url'):\n"
        "    with urllib.request.urlopen(str(probe['download_url']), timeout=30) as resp:\n"
        "        while True:\n"
        "            chunk = resp.read(65536)\n"
        "            if not chunk: break\n"
        "            downloaded += len(chunk)\n"
        "data_dir = Path(os.environ['SKILL_DATA_DIR'])\n"
        "data_dir.mkdir(parents=True, exist_ok=True)\n"
        "big = data_dir / 'long-io.bin'\n"
        "remaining = int(probe.get('workspace_bytes', 0))\n"
        "with big.open('wb') as handle:\n"
        "    block = b'x' * 65536\n"
        "    while remaining > 0:\n"
        "        part = block[:min(len(block), remaining)]\n"
        "        handle.write(part); remaining -= len(part)\n"
        "read_back = 0\n"
        "with big.open('rb') as handle:\n"
        "    while True:\n"
        "        chunk = handle.read(65536)\n"
        "        if not chunk: break\n"
        "        read_back += len(chunk)\n"
        "big.unlink()\n"
        "if probe.get('upload_url'):\n"
        "    body = b'u' * int(probe.get('upload_bytes', 0))\n"
        "    request = urllib.request.Request(str(probe['upload_url']), data=body, method='POST')\n"
        "    with urllib.request.urlopen(request, timeout=30) as resp:\n"
        "        resp.read()\n"
        "out_dir = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "remaining = int(probe.get('output_bytes', 0))\n"
        "with (out_dir / 'artifact.bin').open('wb') as handle:\n"
        "    block = b'o' * 65536\n"
        "    while remaining > 0:\n"
        "        part = block[:min(len(block), remaining)]\n"
        "        handle.write(part); remaining -= len(part)\n"
        "time.sleep(sleep_sec)\n"
        "print(json.dumps({'ok': True, 'downloaded': downloaded, 'read': read_back,"
        " 'output': int(probe.get('output_bytes', 0)), 'slept': sleep_sec}))\n"
    )


class _DataServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 512

    def __init__(self, address: tuple[str, int], profile: LongIoProfile) -> None:
        super().__init__(address, _DataHandler)
        self.profile = profile
        self.lock = threading.Lock()
        self.download_bytes = 0
        self.upload_bytes = 0
        self.download_requests = 0
        self.upload_requests = 0

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return {
                "download_bytes": self.download_bytes,
                "upload_bytes": self.upload_bytes,
                "download_requests": self.download_requests,
                "upload_requests": self.upload_requests,
            }


class _DataHandler(BaseHTTPRequestHandler):
    server: _DataServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/download":
            self.send_error(404)
            return
        remaining = self.server.profile.download_bytes
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(remaining))
        self.end_headers()
        try:
            while remaining > 0:
                part = b"d" * min(65536, remaining)
                self.wfile.write(part)
                remaining -= len(part)
        except OSError:
            return
        with self.server.lock:
            self.server.download_bytes += self.server.profile.download_bytes
            self.server.download_requests += 1

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/upload":
            self.send_error(404)
            return
        expected = int(self.headers.get("Content-Length") or "0")
        received = 0
        digest = hashlib.sha256()
        while received < expected:
            chunk = self.rfile.read(min(65536, expected - received))
            if not chunk:
                break
            received += len(chunk)
            digest.update(chunk)
        if received != expected:
            self.send_error(400)
            return
        with self.server.lock:
            self.server.upload_bytes += received
            self.server.upload_requests += 1
        payload = json.dumps({"bytes": received, "sha256": digest.hexdigest()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _load_diag_module() -> Any:
    path = Path(__file__).resolve().with_name("diag.py")
    spec = importlib.util.spec_from_file_location("muad_long_io_capacity_diag", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_DIAG = _load_diag_module()


def _parse_metrics_text(text: str, *, source: str) -> tuple[Any, ...]:
    """Strict production parser; an idle unit may expose only TYPE/HELP comments."""
    from tests.capacity.metrics import parse_prometheus_text

    return tuple(
        _DIAG.Sample(name=sample.name, labels=dict(sample.labels), value=sample.value)
        for sample in parse_prometheus_text(text, source=source)
    )


def _sample_key(sample: Any) -> tuple[str, tuple[tuple[str, str], ...]]:
    return sample.name, tuple(sorted(sample.labels.items()))


def _scrape_unit_samples(stack: CapacityStack) -> dict[str, tuple[Sample, ...]]:
    snapshots: dict[str, tuple[Any, ...]] = {}
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        for unit in ("agent-runtime", "agent-worker", "console-platform", "im-gateway"):
            for index, instance in enumerate(stack.instances(unit)):
                url = f"{instance.url}/metrics"
                response = client.get(url)
                if response.status_code != 200:
                    raise ProfileError(f"{unit}[{index}] /metrics returned {response.status_code}")
                snapshots[f"{unit}[{index}]"] = _parse_metrics_text(response.text, source=url)
    return snapshots


def _delta_samples(
    before: Mapping[str, Sequence[Any]], after: Mapping[str, Sequence[Any]]
) -> list[Any]:
    if set(before) != set(after):
        raise ProfileError("unit metrics instance set changed during measurement")
    merged: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
    labels_by_key: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, str]] = {}
    for key in sorted(before):
        start = {_sample_key(sample): sample.value for sample in before[key]}
        end = {_sample_key(sample): sample.value for sample in after[key]}
        for sample_key in set(start) | set(end):
            merged[sample_key] += end.get(sample_key, 0.0) - start.get(sample_key, 0.0)
        for sample in after[key]:
            labels_by_key.setdefault(_sample_key(sample), dict(sample.labels))
    return [
        _DIAG.Sample(name=name, labels=labels_by_key[(name, labels)], value=value)
        for (name, labels), value in merged.items()
    ]


def _histogram_summaries(samples: Sequence[Any], family: str) -> dict[str, dict[str, Any]]:
    dimensions: set[tuple[tuple[str, str], ...]] = set()
    for sample in samples:
        if sample.name == family + "_count" or sample.name.startswith(family + "_le_"):
            dimensions.add(tuple(sorted(sample.labels.items())))
    result: dict[str, dict[str, Any]] = {}
    for dimension in sorted(dimensions):
        summary = _DIAG.histogram_summary(
            tuple(samples), family, labels=dict(dimension)
        )
        if summary is None:
            continue
        key = ",".join(f"{name}={value}" for name, value in dimension) or "all"
        result[key] = {
            "labels": dict(dimension),
            "count": summary.count,
            "mean_ms": round(summary.mean * 1000.0, 3),
            "p50_ms": round(summary.p50 * 1000.0, 3),
            "p95_ms": round(summary.p95 * 1000.0, 3),
            "p99_ms": round(summary.p99 * 1000.0, 3),
        }
    return result


def _counter_sum(
    samples: Sequence[Any], name: str, *, labels: Mapping[str, str] | None = None
) -> float:
    wanted = dict(labels or {})
    return float(
        sum(
            sample.value
            for sample in samples
            if sample.name == name
            and all(sample.labels.get(key) == value for key, value in wanted.items())
        )
    )


def _counter_groups(
    samples: Sequence[Any], name: str, keys: Sequence[str]
) -> dict[str, float]:
    grouped: dict[str, float] = defaultdict(float)
    for sample in samples:
        if sample.name != name:
            continue
        label = ",".join(f"{key}={sample.labels.get(key, '')}" for key in keys)
        grouped[label] += sample.value
    return {key: round(value, 6) for key, value in sorted(grouped.items())}


def _gauge_max(snapshots: Mapping[str, Sequence[Any]], name: str) -> float | None:
    values = [
        sample.value
        for samples in snapshots.values()
        for sample in samples
        if sample.name == name
    ]
    return round(max(values), 3) if values else None


def _looks_like_filesystem_path(value: str) -> bool:
    if "\\" in value or ".." in value or "://" in value:
        return True
    return value.startswith(("/tmp/", "/var/", "/Users/", "/home/", "/etc/", "/proc/", "~/"))


def audit_metric_labels(samples: Sequence[Any]) -> dict[str, Any]:
    """Reject high-cardinality/sensitive metric labels; closed labels only."""
    violations: list[str] = []
    for sample in samples:
        for name, value in sample.labels.items():
            if name in _FORBIDDEN_LABEL_NAMES:
                violations.append(f"{sample.name}: forbidden label {name}")
                continue
            if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
                violations.append(f"{sample.name}: invalid label name {name!r}")
            if len(value) > 64:
                violations.append(f"{sample.name}: label {name} value too long ({len(value)})")
            if _UUID_RE.search(value) or _looks_like_filesystem_path(value):
                violations.append(f"{sample.name}: label {name} looks like an identifier/path")
            if _SECRET_RE.search(value):
                violations.append(f"{sample.name}: label {name} looks like a secret")
            if "\n" in value or "\r" in value:
                violations.append(f"{sample.name}: label {name} contains a newline")
    return {
        "ok": not violations,
        "checked_samples": len(samples),
        "violations": violations[:20],
    }


def _process_snapshot(unit_by_pid: Mapping[int, str]) -> dict[str, Any]:
    output = subprocess.check_output(["ps", "-eo", "pid=,ppid=,pcpu=,rss="], text=True)
    by_pid: dict[int, tuple[int, float, int]] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        by_pid[int(parts[0])] = (int(parts[1]), float(parts[2]), int(parts[3]))

    def root_unit(pid: int) -> str | None:
        seen: set[int] = set()
        current = pid
        while current in by_pid and current not in seen:
            seen.add(current)
            if current in unit_by_pid:
                return unit_by_pid[current]
            current = by_pid[current][0]
        return None

    units: dict[str, dict[str, float]] = defaultdict(
        lambda: {"cpu_percent": 0.0, "rss_bytes": 0.0, "process_count": 0.0}
    )
    skill_children = 0
    for pid, (_, cpu, rss_kib) in by_pid.items():
        unit = root_unit(pid)
        if unit is None:
            continue
        units[unit]["cpu_percent"] += cpu
        units[unit]["rss_bytes"] += rss_kib * 1024.0
        units[unit]["process_count"] += 1
        if pid not in unit_by_pid and unit in {"agent-runtime", "agent-worker"}:
            skill_children += 1
    parent = by_pid.get(os.getpid())
    return {
        "units": {name: dict(values) for name, values in sorted(units.items())},
        "skill_children": skill_children,
        "harness": {
            "cpu_percent": parent[1] if parent else 0.0,
            "rss_bytes": parent[2] * 1024.0 if parent else 0.0,
        },
    }


def _summarize_process_samples(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    unit_names = sorted(
        {name for sample in samples for name in sample.get("units", {})}
    )
    units: dict[str, dict[str, Any]] = {}
    for name in unit_names:
        cpu_values = [float(s["units"].get(name, {}).get("cpu_percent", 0.0)) for s in samples]
        rss_values = [float(s["units"].get(name, {}).get("rss_bytes", 0.0)) for s in samples]
        units[name] = {
            "cpu_percent_max": round(max(cpu_values), 2) if cpu_values else 0.0,
            "cpu_percent_mean": round(sum(cpu_values) / len(cpu_values), 2) if cpu_values else 0.0,
            "rss_bytes_max": int(max(rss_values)) if rss_values else 0,
            "rss_bytes_mean": int(sum(rss_values) / len(rss_values)) if rss_values else 0,
        }
    harness_cpu = [float(s["harness"]["cpu_percent"]) for s in samples]
    harness_rss = [float(s["harness"]["rss_bytes"]) for s in samples]
    children = [int(s["skill_children"]) for s in samples]
    return {
        "units": units,
        "skill_child_process_peak": max(children) if children else 0,
        "harness": {
            "cpu_percent_max": round(max(harness_cpu), 2) if harness_cpu else 0.0,
            "rss_bytes_max": int(max(harness_rss)) if harness_rss else 0,
        },
        "sample_count": len(samples),
    }


def _percentile_ms(samples: Sequence[float], ratio: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(ratio * len(ordered) + 0.999999) - 1))
    return round(ordered[index], 3)


def _latency_summary(samples_ms: Sequence[float]) -> dict[str, Any]:
    return {
        "count": len(samples_ms),
        "p50_ms": _percentile_ms(samples_ms, 0.50),
        "p95_ms": _percentile_ms(samples_ms, 0.95),
        "max_ms": round(max(samples_ms), 3) if samples_ms else None,
        "mean_ms": round(sum(samples_ms) / len(samples_ms), 3) if samples_ms else None,
    }


def _cgroup_memory_bytes(root: str | None) -> dict[str, Any]:
    if not root:
        return {"available": False, "reason": "not a K8s cgroup run; pass --cgroup-root on Linux"}
    path = Path(root) / "memory.current"
    try:
        return {"available": True, "memory_current_bytes": int(path.read_text().strip())}
    except (OSError, ValueError) as exc:
        return {"available": False, "reason": f"cgroup memory unreadable: {type(exc).__name__}"}


def _startup_import_cost() -> dict[str, Any]:
    result: dict[str, Any] = {}
    for module in ("muad_agent_runtime.main", "muad_agent_worker.main"):
        code = (
            "import importlib, json, resource, sys, time\n"
            "start=time.perf_counter(); importlib.import_module(" + repr(module) + ")\n"
            "elapsed=(time.perf_counter()-start)*1000\n"
            "unit = 1 if sys.platform == 'darwin' else 1024\n"
            "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit\n"
            "print(json.dumps({'import_ms': round(elapsed, 2), 'max_rss_bytes': rss}))\n"
        )
        try:
            completed = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=60,
                env={**os.environ, "SANDBOX_MODE": "dev-unsafe"},
            )
            payload = json.loads(completed.stdout.strip().splitlines()[-1])
            result[module] = {"ok": completed.returncode == 0, **payload}
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
            result[module] = {"ok": False, "error": type(exc).__name__}
    return result


def _dependency_record() -> dict[str, Any]:
    lock = ROOT / "uv.lock"
    return {
        "uv_lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest() if lock.is_file() else None,
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
        "image_size_bytes": None,
        "image_size_note": "local isolated stack has no container image; V01/K8s records image sizes",
    }


def _skill_phase_metrics(
    rows: Sequence[Mapping[str, Any]], skill_run_ids: set[str],
) -> dict[str, Any]:
    if not skill_run_ids:
        return {}
    startups: list[float] = []
    grace: list[float] = []
    waits: list[float] = []
    execs: list[float] = []
    finalizes: list[float] = []
    for row in rows:
        if str(row["id"]) not in skill_run_ids:
            continue
        events: dict[str, float] = {}
        for name, timestamp in zip(row["phases"] or (), row["times_ms"] or (), strict=True):
            events.setdefault(name, timestamp)
        turn = events.get("ASSISTANT_TURN")
        started = events.get("TOOL_CALL_STARTED")
        waiting = events.get("RUN_WAITING_TOOL")
        completed = events.get("TOOL_CALL")
        terminal = events.get("RUN_COMPLETED", events.get("RUN_FAILED"))
        if turn is not None and started is not None and started >= turn:
            startups.append(started - turn)
        if started is not None and waiting is not None and waiting >= started:
            grace.append(waiting - started)
        if waiting is not None and completed is not None and completed >= waiting:
            waits.append(completed - waiting)
        if started is not None and completed is not None and completed >= started:
            execs.append(completed - started)
        if completed is not None and terminal is not None and terminal >= completed:
            finalizes.append(terminal - completed)
    return {
        "startup": _latency_summary(startups),
        "inline_grace": _latency_summary(grace),
        "wait": _latency_summary(waits),
        "execution": _latency_summary(execs),
        "finalize": _latency_summary(finalizes),
    }


def _redis_command_total(redis_url: str) -> int:
    import redis

    client = redis.Redis.from_url(redis_url, decode_responses=True)
    try:
        stats = client.info("commandstats")
    finally:
        client.close()
    if not isinstance(stats, Mapping):
        raise ProfileError("Redis commandstats response must be a mapping")
    total = 0
    for value in stats.values():
        if isinstance(value, Mapping):
            total += int(value.get("calls") or 0)
    return total


def _chat_client(base_url: str, session: ChatSession) -> httpx.Client:
    return httpx.Client(
        base_url=base_url,
        timeout=20.0,
        trust_env=False,
        cookies={"muad_chat_session": session.cookie},
        headers={"X-Chat-Context": session.context},
    )


def _create_conversation(base_url: str, session: ChatSession, entry_id: uuid.UUID) -> str:
    with _chat_client(base_url, session) as client:
        response = client.post(
            f"/api/v1/webchat/entries/{entry_id}/conversations",
            headers={"Idempotency-Key": f"conv-{uuid.uuid4().hex}"},
        )
    if response.status_code != 201:
        raise ProfileError(f"create conversation failed: HTTP {response.status_code}")
    return str(response.json()["data"]["conversation_id"])


def _read_turn_events(
    stream: httpx.Response, result: dict[str, Any], started: float,
) -> None:
    if stream.status_code != 200:
        result["error"] = f"stream HTTP {stream.status_code}"
        return
    event_type = ""
    for line in stream.iter_lines():
        if line.startswith("event:"):
            event_type = line.split(":", 1)[1].strip()
            continue
        if not line.startswith("data:"):
            continue
        payload = json.loads(line.split(":", 1)[1].strip())
        if event_type == "message.delta":
            result["deltas"] += 1
            if result["first_delta_ms"] is None:
                result["first_delta_ms"] = (time.perf_counter() - started) * 1000.0
        if event_type == "run.error":
            result["error"] = "run.error"
            return
        if event_type in _TERMINAL_EVENTS:
            result["terminal"] = str(
                (payload.get("data") or {}).get("status") or event_type
            )
            break
    if result["terminal"] != "COMPLETED":
        result["error"] = "early_eof" if result["terminal"] is None else "terminal_failure"
        return
    result["final_ms"] = (time.perf_counter() - started) * 1000.0


def _run_chat_turn(
    *,
    base_url: str,
    session: ChatSession,
    entry_id: uuid.UUID,
    conversation_id: str,
    text: str,
    timeout_sec: float,
    barrier: threading.Barrier,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "terminal": None,
        "run_id": None,
        "admission_ms": None,
        "first_delta_ms": None,
        "final_ms": None,
        "error": None,
        "deltas": 0,
    }
    try:
        barrier.wait(timeout=60)
        started = time.perf_counter()
        with _chat_client(base_url, session) as client:
            response = client.post(
                f"/api/v1/webchat/entries/{entry_id}/messages",
                json={
                    "conversation_id": conversation_id,
                    "message_id": f"msg-{uuid.uuid4().hex[:12]}",
                    "text": text,
                    "upload_ids": [],
                },
                headers={"Idempotency-Key": f"{conversation_id}:{uuid.uuid4().hex}"},
            )
            result["admission_ms"] = (time.perf_counter() - started) * 1000.0
            if response.status_code != 202:
                result["error"] = f"admission HTTP {response.status_code}"
                return result
            run_id = str(response.json()["data"]["run_id"])
            result["run_id"] = run_id
            with client.stream(
                "GET",
                f"/api/v1/webchat/runs/{run_id}/events",
                params={"after_seq": 0},
                timeout=httpx.Timeout(10.0, read=timeout_sec),
            ) as stream:
                _read_turn_events(stream, result, started)
    except Exception as exc:  # noqa: BLE001 - recorded per-run failure in report
        result["error"] = type(exc).__name__
    return result


def _profile_source_label(path: Path) -> str:
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(ROOT))
    except ValueError:
        return str(resolved)


def _all_completed(step_reports: Sequence[Mapping[str, Any]]) -> bool:
    if not step_reports:
        return False
    for step in step_reports:
        if step.get("evidence_errors"):
            return False
        for kind in ("chat", "skill"):
            runs = step["runs"][kind]
            if (
                runs["count"] <= 0
                or runs["failed"] != 0
                or runs["errors"]
                or runs["completed"] != runs["count"]
            ):
                return False
    return True


def _configured_inline_grace_ms() -> int | None:
    from muad_common import SharedSettings

    return getattr(SharedSettings(), "local_skill_inline_grace_ms", None)


def _run_evidence(database_url: str, tenant: str, ids: list[uuid.UUID]) -> list[dict[str, Any]]:
    from tests.acceptance.capacity.delivery_harness import db_rows

    return db_rows(database_url, """
        SELECT r.id, r.status, r.error_code, e.calls, e.succeeded, e.tool_error, e.waited,
               e.phases, e.times_ms, a.output_bytes
        FROM runtime.run_record r
        LEFT JOIN LATERAL (
            SELECT count(*) FILTER (WHERE event_type='TOOL_CALL') AS calls,
                   count(*) FILTER (WHERE event_type='TOOL_CALL'
                     AND payload_json->>'tool_name'='execute'
                     AND payload_json #>> '{outcome,business_status}'='SUCCEEDED') AS succeeded,
                   max(payload_json #>> '{outcome,error_code}')
                     FILTER (WHERE event_type='TOOL_CALL') AS tool_error,
                   max(seq) FILTER (WHERE event_type='RUN_WAITING_TOOL')
                     < min(seq) FILTER (WHERE event_type='TOOL_CALL') AS waited,
                   array_agg(event_type ORDER BY seq) AS phases,
                   array_agg(EXTRACT(EPOCH FROM create_time)::float8 * 1000 ORDER BY seq) AS times_ms
            FROM runtime.canonical_event
            WHERE tenant_id=$1 AND run_id=r.id AND NOT is_deleted
              AND event_type IN ('ASSISTANT_TURN','TOOL_CALL_STARTED','RUN_WAITING_TOOL',
                                 'TOOL_CALL','RUN_COMPLETED','RUN_FAILED')
        ) e ON true
        LEFT JOIN LATERAL (
            SELECT sum(size)::bigint AS output_bytes FROM runtime.artifact
            WHERE tenant_id=$1 AND run_id=r.id AND artifact_type='OUTPUT' AND NOT is_deleted
        ) a ON true
        WHERE r.tenant_id=$1 AND r.id=ANY($2::uuid[]) AND NOT r.is_deleted
    """, tenant, ids)


def _verify_runs(
    results: list[dict[str, Any]], rows: Sequence[Mapping[str, Any]],
    skill_count: int, output_bytes: int, require_wait: bool,
) -> None:
    expected = Counter(item["run_id"] for item in results)
    found = Counter(str(row["id"]) for row in rows)
    by_id = {str(row["id"]): row for row in rows}
    for index, item in enumerate(results):
        key = item["run_id"]
        row = by_id.get(key)
        if item.get("error"):
            continue
        if expected[key] != 1 or found[key] != 1 or row is None:
            item["error"] = "missing_or_duplicate_run"
            continue
        item.update(db_status=row["status"], db_error=row["error_code"], tool_error=row.get("tool_error"))
        if row["status"] != "COMPLETED" or row["error_code"]:
            item["error"] = "db_terminal"
        elif item["terminal"] != "COMPLETED" or item["final_ms"] is None:
            item["error"] = "missing_terminal"
        elif index >= skill_count:
            if item["first_delta_ms"] is None:
                item["error"] = "missing_delta"
        elif row["calls"] != 1 or row["succeeded"] != 1:
            item["error"] = "skill_failed"
        elif row["output_bytes"] != output_bytes:
            item["error"] = "output_mismatch"
        elif require_wait and not row["waited"]:
            item["error"] = "wait_missing"


def _configure_probes(
    probe_url: str, profile: LongIoProfile, skill_key: str, data_port: int,
) -> None:
    from tests.acceptance.capacity.delivery_harness import (
        PROBE_API_KEY,
        set_probe_behavior,
    )

    chat_deltas = [f"chat-{index}-" for index in range(profile.chat_deltas)]
    set_probe_behavior(
        probe_url,
        {
            "latency_ms": profile.chat_latency_ms,
            "chunk_interval_ms": profile.chat_chunk_interval_ms,
            "deltas": chat_deltas,
        },
        api_key=CHAT_PROBE_KEY,
    )
    set_probe_behavior(
        probe_url,
        {
            "tool_call": {
                "name": "execute",
                "arguments": {
                    "target": "skill",
                    "skill_key": skill_key,
                    "input": {
                        "sleep_sec": profile.sleep_sec,
                        "probe": {
                            "download_url": f"http://127.0.0.1:{data_port}/download",
                            "upload_url": f"http://127.0.0.1:{data_port}/upload",
                            "workspace_bytes": profile.workspace_file_bytes,
                            "output_bytes": profile.output_bytes,
                            "upload_bytes": profile.upload_bytes,
                        },
                    },
                    "timeout_sec": profile.run_timeout_sec,
                },
            },
            "deltas": ["长 IO Skill 完成"],
        },
        api_key=PROBE_API_KEY,
    )


def _sample_processes(stack: CapacityStack, stop: threading.Event) -> list[dict[str, Any]]:
    units = {instance.pid: instance.unit for instance in stack.all_instances()}
    samples = []
    while not stop.is_set():
        samples.append(_process_snapshot(units))
        stop.wait(0.1)
    return samples


def _run_turns(
    stack: CapacityStack, step_n: int, timeout_sec: float,
    skill_users: Sequence[tuple[ChatSession, uuid.UUID]],
    chat_users: Sequence[tuple[ChatSession, uuid.UUID]],
) -> tuple[list[dict[str, Any]], float, dict[str, Any]]:
    total_runs = len(skill_users) + len(chat_users)
    barrier = threading.Barrier(total_runs + 1)
    stop = threading.Event()
    url = stack.proxy.url
    with ThreadPoolExecutor(max_workers=total_runs + 1) as executor:
        sampler = executor.submit(_sample_processes, stack, stop)
        try:
            turns = [
                (session, entry_id, _create_conversation(url, session, entry_id), f"{kind} n={step_n} #{i}")
                for kind, users in (("long io skill", skill_users), ("streaming chat", chat_users))
                for i, (session, entry_id) in enumerate(users)
            ]
            started = time.perf_counter()
            futures = [
                executor.submit(
                    _run_chat_turn,
                    base_url=url,
                    session=session,
                    entry_id=entry_id,
                    conversation_id=conversation_id,
                    text=text,
                    timeout_sec=timeout_sec,
                    barrier=barrier,
                )
                for session, entry_id, conversation_id, text in turns
            ]
            barrier.wait(timeout=60)
            results = [future.result() for future in futures]
            elapsed = time.perf_counter() - started
        finally:
            stop.set()
    return results, elapsed, _summarize_process_samples(sampler.result())


def _summarize_runs(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    admissions = [float(item["admission_ms"]) for item in items if item["admission_ms"] is not None]
    first_deltas = [float(item["first_delta_ms"]) for item in items if item["first_delta_ms"] is not None]
    finals = [
        float(item["final_ms"]) for item in items if item["final_ms"] is not None and not item["error"]
    ]
    completed = sum(1 for item in items if not item["error"])
    failed = len(items) - completed
    return {
        "count": len(items),
        "completed": completed,
        "failed": failed,
        "errors": [item["error"] for item in items if item.get("error")],
        "admission_ms": _latency_summary(admissions),
        "first_delta_ms": _latency_summary(first_deltas),
        "final_ms": _latency_summary(finals),
    }


def _tool_metrics(
    delta_samples: Sequence[Sample], after_metrics: Mapping[str, Sequence[Sample]],
    committed_bytes: int,
) -> dict[str, Any]:
    output_counts = _counter_groups(
        delta_samples, "output_registration_total", ("stage", "status")
    )
    output_bytes = _counter_groups(delta_samples, "output_registration_bytes_total", ("stage",))
    output_latency = _histogram_summaries(delta_samples, "output_registration_latency_seconds")
    local_wait = _counter_groups(delta_samples, "local_skill_wait_total", ("state", "reason"))
    skill_execution_latency = _histogram_summaries(
        delta_samples, "skill_execution_duration_seconds"
    )
    parse_inflight = _gauge_max(after_metrics, "document_parse_inflight")
    parse_total = _counter_sum(delta_samples, "document_parse_total")
    return {
        "skill_execution_ms": skill_execution_latency,
        "local_skill_wait": local_wait,
        "output_registration": {
            "counts": output_counts,
            "committed_bytes": committed_bytes,
            "bytes": output_bytes,
            "latency_ms": output_latency,
            "backpressure_failures": {
                key: value
                for key, value in output_counts.items()
                if key.endswith("status=failed")
            },
        },
        "document_parse": {
            "available": parse_inflight is not None or parse_total > 0,
            "exercised": bool(parse_total),
            "counts": _counter_groups(delta_samples, "document_parse_total", ("status",)),
            "concurrency_max": parse_inflight,
            "latency_ms": _histogram_summaries(delta_samples, "document_parse_seconds"),
            "note": (
                "metrics recorded by the shared A09 extractor; "
                "this profile has no document attachment"
            ),
        },
    }


def _event_batch_metrics(delta_samples: Sequence[Sample]) -> dict[str, Any]:
    phases = (
        "enqueue", "queue", "wait", "flush", "lock", "conversation_lock", "run_lock",
        "continuation_lock", "clock", "seq", "insert", "commit", "wake",
    )
    return {
        "groups": _counter_groups(delta_samples, "event_batch_wait_seconds_count", ("status",)),
        "events": _counter_sum(delta_samples, "event_batch_events_total"),
        "flushes": _counter_sum(delta_samples, "event_batch_flushes_total"),
        **{
            f"{phase}_ms": _histogram_summaries(delta_samples, f"event_batch_{phase}_seconds")
            for phase in phases
        },
    }


def _runtime_metrics(
    delta_samples: Sequence[Sample], after_metrics: Mapping[str, Sequence[Sample]],
    elapsed: float, commands: int, processes: dict[str, Any], results: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    admissions = _counter_groups(delta_samples, "run_admission_total", ("status",))
    commits_count = _counter_sum(delta_samples, "db_commit_seconds_count")
    checkouts = _counter_groups(delta_samples, "db_pool_checkout_total", ("status",))
    returns = _counter_sum(delta_samples, "db_connection_hold_seconds_count")
    return {
        "admission_total": admissions,
        "queue_timeout_total": _counter_sum(delta_samples, "run_queue_timeout_total"),
        "first_delta_ms": _latency_summary(
            [float(item["first_delta_ms"]) for item in results if item["first_delta_ms"] is not None]
        ),
        "slots_configured": _gauge_max(after_metrics, "runtime_execution_slots"),
        "inflight_max": _gauge_max(after_metrics, "runtime_execution_inflight"),
        "queue_depth_max": _gauge_max(after_metrics, "runtime_queue_depth"),
        "oldest_queue_age_sec_max": _gauge_max(after_metrics, "runtime_oldest_queue_age_seconds"),
        "db_pool": {
            "checkouts": checkouts,
            "returns": returns,
            # A connection can cross either edge of the measurement window.
            "checked_out_delta": checkouts.get("status=ok", 0) - returns,
            "checkout_ms": _histogram_summaries(delta_samples, "db_pool_checkout_seconds"),
            "hold_ms": _histogram_summaries(delta_samples, "db_connection_hold_seconds"),
            "commit_ms": _histogram_summaries(delta_samples, "db_commit_seconds"),
            "commits_per_sec": round(commits_count / elapsed, 3) if elapsed > 0 else 0.0,
            "size_max": _gauge_max(after_metrics, "db_pool_size"),
            "checked_out_max": _gauge_max(after_metrics, "db_pool_checked_out"),
        },
        "event_batch": _event_batch_metrics(delta_samples),
        "redis": {
            "commands": commands,
            "commands_per_sec": round(commands / elapsed, 3) if elapsed > 0 else 0.0,
        },
        "event_loop_lag_ms": _histogram_summaries(delta_samples, "event_loop_lag_seconds"),
        "gc_pause_ms": _histogram_summaries(delta_samples, "gc_pause_seconds"),
        "processes": processes,
    }


def _verified_runs(
    stack: CapacityStack, profile: LongIoProfile, results: list[dict[str, Any]], step_n: int,
) -> tuple[dict[str, Any], int]:
    skill_results, chat_results = results[:step_n], results[step_n:]
    grace = _configured_inline_grace_ms()
    ids = [uuid.UUID(item["run_id"]) for item in results if item["run_id"]]
    read_started = time.perf_counter()
    rows = _run_evidence(stack.database_url, stack.tenant_id, ids)
    read_ms = (time.perf_counter() - read_started) * 1000
    _verify_runs(
        results, rows, step_n, profile.output_bytes,
        grace is not None and profile.sleep_sec * 1000 > grace,
    )
    skill_run_ids = {item["run_id"] for item in skill_results if item["run_id"]}
    details = (
        "run_id", "terminal", "db_status", "db_error", "tool_error",
        "admission_ms", "first_delta_ms", "final_ms", "error", "deltas",
    )
    return {
        "evidence_query_ms": read_ms,
        "workload": {
            "long_skill_runs": step_n,
            "chat_runs": len(chat_results),
            "inline_grace_ms_configured": grace,
        },
        "runs": {"chat": _summarize_runs(chat_results), "skill": _summarize_runs(skill_results)},
        "skill_stages_ms": _skill_phase_metrics(rows, skill_run_ids),
        "runs_detail": [
            {
                "kind": "skill" if index < step_n else "chat",
                **{key: item.get(key) for key in details},
            }
            for index, item in enumerate(results)
        ],
    }, sum(row["output_bytes"] or 0 for row in rows)


def _run_step(
    *, stack: CapacityStack, profile: LongIoProfile, step_n: int,
    skill_users: Sequence[tuple[ChatSession, uuid.UUID]],
    chat_users: Sequence[tuple[ChatSession, uuid.UUID]],
    skill_key: str, data_server: _DataServer,
) -> dict[str, Any]:
    _configure_probes(stack.model_probe.url, profile, skill_key, data_server.server_address[1])
    before_metrics = _scrape_unit_samples(stack)
    redis_before = _redis_command_total(stack.redis_url)
    data_before = data_server.snapshot()
    results, elapsed, processes = _run_turns(
        stack, step_n, profile.run_timeout_sec, skill_users[:step_n], chat_users
    )
    after_metrics = _scrape_unit_samples(stack)
    redis_after = _redis_command_total(stack.redis_url)
    data_after = data_server.snapshot()
    delta_samples = _delta_samples(before_metrics, after_metrics)
    audit = audit_metric_labels([sample for samples in after_metrics.values() for sample in samples])
    if not audit["ok"]:
        raise ProfileError(f"metric label audit failed: {audit['violations']}")
    verified, committed_bytes = _verified_runs(stack, profile, results, step_n)
    http = {key: value - data_before[key] for key, value in data_after.items()}
    expected_http = {
        "download_bytes": step_n * profile.download_bytes,
        "upload_bytes": step_n * profile.upload_bytes,
        "download_requests": step_n,
        "upload_requests": step_n,
    }
    return {
        "n": step_n,
        "elapsed_sec": round(elapsed, 3),
        **verified,
        **_tool_metrics(delta_samples, after_metrics, committed_bytes),
        "runtime": _runtime_metrics(
            delta_samples, after_metrics, elapsed, redis_after - redis_before, processes, results
        ),
        "controlled_http": http,
        "label_audit": audit,
        "evidence_errors": [key for key, value in expected_http.items() if http[key] != value],
    }


def _build_profile_stack(root: Path) -> CapacityStack:
    from tests.acceptance.capacity.delivery_harness import build_stack, create_datastore_handle
    from tests.acceptance.datastores import drop_datastore
    from tests.capacity.profile import load_profile as load_stack_profile

    stack_profile = load_stack_profile(STACK_PROFILE_PATH)
    datastore = create_datastore_handle()
    try:
        stack: CapacityStack = build_stack(
            root=root,
            profile=stack_profile,
            datastore=datastore,
            service_env={
                "console-platform": {"DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "0"},
                "agent-runtime": {
                    "DB_POOL_SIZE": "4",
                    "DB_MAX_OVERFLOW": "0",
                    "RUNTIME_EXECUTION_CONCURRENCY": str(RUNTIME_EXECUTION_CONCURRENCY),
                    "MODEL_HTTP_MAX_CONNECTIONS": "16",
                    "MODEL_HTTP_MAX_KEEPALIVE": "16",
                    "CHANNEL_DELIVERY_POLL_SEC": "1",
                    "RUN_EVENT_FALLBACK_POLL_SEC": "1",
                    "LOOP_LAG_INTERVAL_MS": "250",
                    "GC_PROBE": "1",
                },
                "agent-worker": {
                    "DB_POOL_SIZE": "2",
                    "DB_MAX_OVERFLOW": "0",
                    "WORKER_POLL_INTERVAL_SEC": "1",
                },
                "im-gateway": {"DB_POOL_SIZE": "2", "DB_MAX_OVERFLOW": "0"},
            },
        )
        return stack
    except BaseException:
        drop_datastore(datastore.name, datastore.admin_database_url, datastore.redis_url)
        raise


def _seed_profile(stack: CapacityStack) -> tuple[SeededDelivery, SeededDelivery, str]:
    from tests.acceptance.capacity.delivery_harness import (
        PROBE_API_KEY,
        bind_probe_credential,
        db_scalar,
        seed_delivery_control,
    )

    skill_seed = seed_delivery_control(
        stack.database_url,
        stack.tenant_id,
        redis_url=stack.redis_url,
        artifacts_root=stack.artifacts_root,
        skill_execution_mode="SYNC",
        skill_script=build_skill_script(),
        platform_settings={
            "capacity": {
                "max_open_runs_per_user": 100,
                "max_open_runs_per_tenant": 2000,
            },
            "model_pool": {"dispatch_epoch_sec": 3600},
        },
        api_key=PROBE_API_KEY,
    )
    chat_seed = seed_delivery_control(
        stack.database_url,
        stack.tenant_id,
        redis_url=stack.redis_url,
        api_key=CHAT_PROBE_KEY,
    )
    if skill_seed.skill_id is None:
        raise ProfileError("skill seed did not create a skill row")
    skill_key = db_scalar(
        stack.database_url,
        "SELECT key FROM control.skill WHERE tenant_id = $1 AND id = $2 AND NOT is_deleted",
        stack.tenant_id, skill_seed.skill_id,
    )
    if not skill_key:
        raise ProfileError("seeded skill is unavailable for the profile tenant")
    stack.start()
    for seed in (skill_seed, chat_seed):
        bind_probe_credential(stack.database_url, seed.credential_id, f"{stack.model_probe.url}/v1")
    return skill_seed, chat_seed, skill_key


def _profile_users(
    stack: CapacityStack, seed: SeededDelivery, count: int, prefix: str,
) -> list[tuple[ChatSession, uuid.UUID]]:
    from tests.acceptance.capacity.delivery_harness import exchange_chat_session
    from tests.acceptance.capacity.execution_support import seed_chat_users

    users = seed_chat_users(
        stack.database_url, tenant_id=stack.tenant_id, agent_id=seed.agent_id,
        count=count, user_prefix=prefix,
    )
    return [
        (exchange_chat_session(stack.proxy.url, user.token, user.user_id), seed.entry_id)
        for user in users
    ]


def _profile_report(
    profile: LongIoProfile, profile_hash: str, profile_source: str | None, cgroup_root: str | None,
    tenant_id: str, step_reports: list[dict[str, Any]], elapsed: float,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "profile": {
            "name": profile.name,
            "hash": profile_hash,
            "source": profile_source or _profile_source_label(DEFAULT_PROFILE_PATH),
            "payload": profile.public_dict(),
        },
        "environment": {
            "platform": "local-isolated-stack",
            "profile_hash": profile_hash,
            "dependencies": _dependency_record(),
            "startup_import": _startup_import_cost(),
            "cgroup_memory": _cgroup_memory_bytes(cgroup_root),
            "stack": {
                "tenant_id": tenant_id,
                "units": ["console-platform", "agent-runtime", "agent-worker", "im-gateway"],
                "replicas_per_unit": 1,
                "runtime_execution_concurrency": RUNTIME_EXECUTION_CONCURRENCY,
                "sandbox_mode": os.environ.get("SANDBOX_MODE", "dev-unsafe"),
            },
            "valid_for_production_capacity": False,
            "note": "local isolated stack; 1C/2Gi NFS target capacity is V01/TASK-020",
        },
        "steps": step_reports,
        "summary": {
            "elapsed_sec": round(elapsed, 3),
            "ladder": [step["n"] for step in step_reports],
            "total_runs": sum(
                step["runs"]["chat"]["count"] + step["runs"]["skill"]["count"]
                for step in step_reports
            ),
            "all_completed": _all_completed(step_reports),
        },
    }


def run_profile(
    profile: LongIoProfile,
    profile_hash: str,
    *,
    ladder: Sequence[int] | None = None,
    work_dir: Path | None = None,
    cgroup_root: str | None = None,
    profile_source: str | None = None,
) -> dict[str, Any]:
    """Run the real isolated-stack profile and return the JSON report."""
    steps = _ladder(profile.ladder if ladder is None else ladder)
    os.environ.setdefault("SANDBOX_MODE", "dev-unsafe")
    root = Path(work_dir or tempfile.mkdtemp(prefix="muad-longio-profile-"))
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        stack = _build_profile_stack(root)
        cleanup.callback(stack.teardown)
        skill_seed, chat_seed, skill_key = _seed_profile(stack)
        skill_users = _profile_users(stack, skill_seed, max(steps), "longio-skill-user")
        chat_users = _profile_users(stack, chat_seed, profile.chat_runs_per_step, "longio-chat-user")
        data_server = cleanup.enter_context(_DataServer(("127.0.0.1", 0), profile))
        data_thread = threading.Thread(target=data_server.serve_forever, daemon=True)
        data_thread.start()
        cleanup.callback(data_server.shutdown)
        started = time.monotonic()
        step_reports = [
            _run_step(
                stack=stack,
                profile=profile,
                step_n=step_n,
                skill_users=skill_users,
                chat_users=chat_users,
                skill_key=skill_key,
                data_server=data_server,
            )
            for step_n in steps
        ]
        elapsed = time.monotonic() - started
        return _profile_report(
            profile, profile_hash, profile_source, cgroup_root, stack.tenant_id, step_reports, elapsed
        )


REQUIRED_STEP_KEYS = (
    "n",
    "workload",
    "runs",
    "skill_stages_ms",
    "skill_execution_ms",
    "local_skill_wait",
    "output_registration",
    "document_parse",
    "runtime",
    "controlled_http",
    "runs_detail",
    "label_audit",
)
REQUIRED_REPORT_KEYS = ("schema_version", "profile", "environment", "steps", "summary")


def report_schema_errors(report: Mapping[str, Any]) -> list[str]:
    errors = [f"report missing {key}" for key in REQUIRED_REPORT_KEYS if key not in report]
    steps = report.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("report steps must be non-empty")
        return errors
    for index, step in enumerate(steps):
        if not isinstance(step, Mapping):
            errors.append(f"step[{index}] is not a mapping")
            continue
        for key in REQUIRED_STEP_KEYS:
            if key not in step:
                errors.append(f"step[{index}] missing {key}")
        runtime = step.get("runtime")
        if isinstance(runtime, Mapping):
            for key in (
                "admission_total",
                "first_delta_ms",
                "db_pool",
                "event_batch",
                "redis",
                "event_loop_lag_ms",
                "processes",
            ):
                if key not in runtime:
                    errors.append(f"step[{index}].runtime missing {key}")
    return errors


def _timing_rows(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    rows = [
        "", "## Database connections and event groups", "",
        "A connection held across a measurement boundary can leave a nonzero net change.", "",
        "| N | acquired | timeout | cancelled | failed | returned | net change |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for step in steps:
        pool = step["runtime"]["db_pool"]
        checkouts = pool.get("checkouts", {})
        rows.append(
            f"| {step['n']} | {checkouts.get('status=ok', 0):g} | {checkouts.get('status=timeout', 0):g} "
            f"| {checkouts.get('status=cancelled', 0):g} | {checkouts.get('status=failed', 0):g} "
            f"| {pool.get('returns', 0):g} | {pool.get('checked_out_delta', 0):g} |"
        )
    rows.extend([
        "",
        "Group wait includes enqueue and queue time. Flush and commit are per batch. "
        "Wake counts post-commit callbacks.", "",
        "| N | scope | phase | outcome | samples | mean ms | p95 ms |",
        "|---:|---|---|---|---:|---:|---:|",
    ])
    for step in steps:
        for scope in ("db_pool", "event_batch"):
            for phase, dimensions in step["runtime"][scope].items():
                if not phase.endswith("_ms"):
                    continue
                for outcome, sample in dimensions.items():
                    rows.append(
                        f"| {step['n']} | {scope} | {phase.removesuffix('_ms')} | {outcome} "
                        f"| {sample['count']} | {sample['mean_ms']} | {sample['p95_ms']} |"
                    )
    return rows


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        f"# Long-IO Skill mixed capacity report ({report['profile']['name']})",
        "",
        f"- profile hash: `{report['profile']['hash']}`",
        f"- platform: `{report['environment']['platform']}`",
        f"- all completed: `{report['summary']['all_completed']}`",
        f"- total elapsed: `{report['summary']['elapsed_sec']}s`",
        "",
        "| N | skill runs | chat runs | skill p95 ms | chat first-delta p95 ms "
        "| output bytes | redis ops | runtime CPU max % | runtime RSS max MB |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for step in report["steps"]:
        skill = (step["runs"]["skill"].get("final_ms") or {}).get("p95_ms")
        chat = (step["runs"]["chat"].get("first_delta_ms") or {}).get("p95_ms")
        bytes_total = step["output_registration"].get("committed_bytes", 0)
        runtime = step["runtime"]
        processes = (runtime.get("processes") or {}).get("units", {}).get("agent-runtime", {})
        lines.append(
            f"| {step['n']} | {step['runs']['skill']['count']} | {step['runs']['chat']['count']} "
            f"| {skill} | {chat} | {int(bytes_total)} | {runtime.get('redis', {}).get('commands')} "
            f"| {processes.get('cpu_percent_max', 0)} "
            f"| {round(processes.get('rss_bytes_max', 0) / 1048576, 1)} |"
        )
    lines.extend(_timing_rows(report["steps"]))
    lines.extend(
        [
            "",
            "Detailed JSON includes per-step stage latency, DB pool/commit, event-loop lag, "
            "GC, process tree samples, Skill wait/exit metrics, output-registration counts/bytes/latency, "
            "dependency/import records and label audit.",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_PATH)
    parser.add_argument("--ladder", help="comma-separated N ladder override")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--report-out", type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--cgroup-root")
    args = parser.parse_args(argv)
    profile, digest = load_profile(args.profile)
    ladder = (
        tuple(int(item) for item in args.ladder.split(",") if item.strip())
        if args.ladder
        else None
    )
    report = run_profile(
        profile,
        digest,
        ladder=ladder,
        work_dir=args.work_dir,
        cgroup_root=args.cgroup_root,
        profile_source=_profile_source_label(args.profile),
    )
    errors = report_schema_errors(report)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if errors:
        raise ProfileError("; ".join(errors))
    markdown = render_markdown(report)
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0 if report["summary"]["all_completed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
