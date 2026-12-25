"""长 IO / 输出复制 / 共享工作区基线测量（TASK-010：I03/I04/I07）。

只读测量，不改生产路径：
- I03：1 MiB 分块流式 + sha256（现默认）对比 sendfile / copy_file_range（若平台可用），
  同时覆盖复制+校验语义、CPU/耗时/字节与跨卷能力；仅在目标 NFS 证明净收益且校验等价时
  才允许后续评审替换。
- I04：多并发混合大小文件走真实 `asyncio.to_thread` + `copy_stream_to_temp`，记录线程等待、
  事件循环 lag、P50/P95、CPU/RSS、哈希字节、取消退出等待与锁状态。
- I07：复用真实 `WorkspaceLayout` / `scan_workspace_usage` 测共享单树扫描成本，并核对
  共享/隔离/TTL/草稿隐藏/凭据可见性边界（不改策略）。

用法：
    uv run python scripts/capacity/long_io_skill_measurements.py \
        --json-out /tmp/long-io.json
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import io
import json
import os
import resource
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from muad_agent_core.sandbox.workspace import (
    WORKSPACE_DRAFT_ENTRIES,
    WorkspaceLayout,
    scan_workspace_usage,
)
from muad_agent_core.skill.contracts import checksum_file
from muad_artifact_store.immutable import (
    STREAM_CHUNK_BYTES,
    ArtifactContentMismatch,
    copy_stream_to_temp,
)

MIB = 1024 * 1024
DEFAULT_SIZE_BYTES = 16 * MIB
DEFAULT_SMALL_BYTES = 64 * 1024
DEFAULT_LARGE_FILES = 4
DEFAULT_SMALL_FILES = 100
DEFAULT_CONCURRENCY = 4
DEFAULT_REPEATS = 5
DEFAULT_SCAN_FILES = 100
COPY_BENEFIT_GATE = 1.25
CONTENTION_TAIL_RATIO = 4.0
CONTENTION_THROUGHPUT_GAIN = 1.2
_PATTERN = bytes(range(256)) * 4096


def _percentile(samples: list[float], ratio: float) -> float:
    ordered = sorted(samples)
    if not ordered:
        raise ValueError("samples must not be empty")
    index = min(len(ordered) - 1, max(0, int(ratio * len(ordered) + 0.999999) - 1))
    return ordered[index]


def _latency_summary(samples_seconds: list[float]) -> dict[str, Any]:
    ms = [value * 1000.0 for value in samples_seconds]
    return {
        "samples_ms": [round(value, 4) for value in ms],
        "p50_ms": round(_percentile(samples_seconds, 0.50) * 1000.0, 4),
        "p95_ms": round(_percentile(samples_seconds, 0.95) * 1000.0, 4),
        "max_ms": round(max(samples_seconds) * 1000.0, 4),
        "mean_ms": round(statistics.fmean(samples_seconds) * 1000.0, 4),
    }


def _peak_rss_bytes() -> int:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS ru_maxrss 单位是字节，Linux 是 KiB。
    return int(usage if sys.platform == "darwin" else usage * 1024)


def _write_source(path: Path, size: int) -> None:
    if size <= 0:
        raise ValueError("source size must be positive")
    path.parent.mkdir(parents=True, exist_ok=True)
    remaining = size
    with path.open("wb") as handle:
        while remaining:
            chunk = _PATTERN[: min(len(_PATTERN), remaining)]
            handle.write(chunk)
            remaining -= len(chunk)


def _kernel_sendfile(source: Path, dest: Path, size: int) -> None:
    src_fd = os.open(source, os.O_RDONLY)
    dst_fd = -1
    try:
        dst_fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        offset = 0
        remaining = size
        while remaining:
            sent = os.sendfile(dst_fd, src_fd, offset, min(remaining, 8 * MIB))
            if sent <= 0:
                raise OSError(errno.EIO, "sendfile made no progress")
            offset += sent
            remaining -= sent
    finally:
        os.close(src_fd)
        if dst_fd >= 0:
            os.close(dst_fd)


def _kernel_copy_file_range(source: Path, dest: Path, size: int) -> None:
    copy_range = getattr(os, "copy_file_range", None)
    if copy_range is None:
        raise OSError(errno.ENOSYS, "copy_file_range is unavailable")
    src_fd = os.open(source, os.O_RDONLY)
    dst_fd = -1
    try:
        dst_fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        remaining = size
        while remaining:
            copied = copy_range(src_fd, dst_fd, min(remaining, 8 * MIB))
            if copied <= 0:
                raise OSError(errno.EIO, "copy_file_range made no progress")
            remaining -= copied
    finally:
        os.close(src_fd)
        if dst_fd >= 0:
            os.close(dst_fd)


def _copy_verified(name: str, source: Path, dest: Path, size: int, checksum: str) -> None:
    if name == "chunked":
        with source.open("rb") as stream:
            copy_stream_to_temp(dest, stream, expected_size=size, expected_checksum=checksum)
        return
    if name == "sendfile":
        _kernel_sendfile(source, dest, size)
    elif name == "copy_file_range":
        _kernel_copy_file_range(source, dest, size)
    else:
        raise ValueError(f"unknown kernel strategy: {name}")
    # 内核复制不计算摘要，必须再读一遍校验。
    if checksum_file(dest) != checksum:
        raise ArtifactContentMismatch("kernel copy checksum mismatch")


def _measure_strategy(
    name: str, source: Path, staging: Path, checksum: str, size: int, repeats: int,
) -> dict[str, Any]:
    kernel = name != "chunked"
    if kernel and not hasattr(os, name):
        return {
            "strategy": name,
            "supported": False,
            "reason": "not available on this platform",
        }
    samples: list[float] = []
    cpu_samples: list[float] = []
    dest = staging / f"{name}.tmp"
    for _ in range(repeats):
        started_cpu = time.process_time()
        started = time.perf_counter()
        try:
            _copy_verified(name, source, dest, size, checksum)
            samples.append(time.perf_counter() - started)
            cpu_samples.append(time.process_time() - started_cpu)
        except OSError as exc:
            if not kernel:
                raise
            return {
                "strategy": name,
                "supported": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "errno": exc.errno,
            }
        finally:
            dest.unlink(missing_ok=True)
    return {
        "strategy": name,
        "supported": True,
        "repeats": repeats,
        **_latency_summary(samples),
        "cpu_seconds_mean": round(statistics.fmean(cpu_samples), 6),
        "bytes": size,
        "hash_bytes_per_copy": size,
        "logical_read_bytes_per_copy": size * 2 if kernel else size,
        "checksum_equivalent": True,
        "cross_volume_supported": "requires target filesystem verification" if kernel else True,
        "cpu_seconds_samples": [round(value, 6) for value in cpu_samples],
    }


def _copy_decision(
    results: list[dict[str, Any]], same_device: bool, mismatch_rejected: bool,
) -> dict[str, Any]:
    chunked, *kernels = results
    supported_kernels = [item for item in kernels if item["supported"]]
    best_speedup = max(
        (chunked["p95_ms"] / max(item["p95_ms"], 0.001) for item in supported_kernels),
        default=None,
    )
    gate_passed = bool(
        same_device
        and best_speedup is not None
        and best_speedup >= COPY_BENEFIT_GATE
        and mismatch_rejected
        and all(item["checksum_equivalent"] for item in supported_kernels)
    )
    return {
        "best_kernel_p95_speedup": (
            round(best_speedup, 3) if best_speedup is not None else None
        ),
        "gate": {
            "min_p95_speedup": COPY_BENEFIT_GATE,
            "requires": [
                "checksum and size semantics equivalent",
                "tampered same-size content rejected",
                "cross-volume/NFS verified on target",
            ],
            "gate_passed_locally": gate_passed,
        },
        "decision": (
            "keep_copy_stream_to_temp_default"
            if not gate_passed
            else "candidate_only_requires_target_nfs_review"
        ),
        "production_change": "none",
    }


def measure_copy_strategies(
    work_dir: Path,
    *,
    size: int = DEFAULT_SIZE_BYTES,
    repeats: int = DEFAULT_REPEATS,
    staging_dir: Path | None = None,
) -> dict[str, Any]:
    if size <= 0 or repeats <= 0:
        raise ValueError("size and repeats must be positive")
    source = work_dir / "i03-source.bin"
    _write_source(source, size)
    checksum = checksum_file(source)
    staging = staging_dir or work_dir / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    same_device = os.stat(source).st_dev == os.stat(staging).st_dev
    with tempfile.TemporaryDirectory(dir=staging, prefix="measure-") as scratch:
        results = [
            _measure_strategy(name, source, Path(scratch), checksum, size, repeats)
            for name in ("chunked", "sendfile", "copy_file_range")
        ]
        wrong = "sha256:" + hashlib.sha256(b"not-the-source").hexdigest()
        try:
            _copy_verified("chunked", source, Path(scratch) / "corrupt.tmp", size, wrong)
        except ArtifactContentMismatch:
            mismatch_rejected = True
        else:
            mismatch_rejected = False
    return {
        "source_bytes": size,
        "staging_same_device": same_device,
        "cross_volume_verified": False,
        "cross_volume_note": "设备号仅反映本次挂载，需在目标 RWX/NFS 上复跑并核对跨卷行为",
        "checksum_mismatch_rejected": mismatch_rejected,
        "strategies": results,
        **_copy_decision(results, same_device, mismatch_rejected),
    }


@dataclass(slots=True)
class _CopyMeasurement:
    submitted_to_thread_start: float
    copy_seconds: float


def _copy_in_thread(
    source: Path,
    dest: Path,
    size: int,
    checksum: str,
    submitted: float,
) -> _CopyMeasurement:
    started = time.perf_counter()
    try:
        _copy_verified("chunked", source, dest, size, checksum)
        ended = time.perf_counter()
    finally:
        dest.unlink(missing_ok=True)
    return _CopyMeasurement(
        submitted_to_thread_start=max(0.0, started - submitted),
        copy_seconds=max(0.0, ended - started),
    )


class _SlowReader(io.BytesIO):
    def __init__(self, data: bytes, delay_sec: float) -> None:
        super().__init__(data)
        self._delay_sec = delay_sec

    def read(self, size: int | None = -1) -> bytes:
        time.sleep(self._delay_sec)
        return super().read(size)


async def _monitor_lag(stop: asyncio.Event) -> list[float]:
    samples = []
    while not stop.is_set():
        before = time.perf_counter()
        await asyncio.sleep(0.005)
        samples.append(max(0.0, time.perf_counter() - before - 0.005))
    return samples


async def _run_concurrent_copies(
    files: list[tuple[Path, Path, int, str]],
    *,
    concurrency: int,
) -> dict[str, Any]:
    semaphore = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    waits: list[float] = []
    copies: list[float] = []
    in_flight = 0
    max_in_flight = 0

    async def one(source: Path, dest: Path, size: int, checksum: str) -> None:
        nonlocal in_flight, max_in_flight
        async with semaphore:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                submitted = time.perf_counter()
                measured = await asyncio.to_thread(
                    _copy_in_thread, source, dest, size, checksum, submitted
                )
                finished = time.perf_counter()
                latencies.append(finished - submitted)
                waits.append(measured.submitted_to_thread_start)
                copies.append(measured.copy_seconds)
            finally:
                in_flight -= 1

    stop = asyncio.Event()
    monitor = asyncio.create_task(_monitor_lag(stop))
    started_cpu = time.process_time()
    started = time.perf_counter()
    try:
        await asyncio.gather(*(one(*file) for file in files))
    finally:
        wall = time.perf_counter() - started
        cpu = time.process_time() - started_cpu
        stop.set()
        lag_samples = await monitor
    return {
        "concurrency": concurrency,
        "max_in_flight": max_in_flight,
        **_latency_summary(latencies),
        **_copy_metrics(waits, copies, lag_samples, wall, cpu, sum(file[2] for file in files)),
    }


def _copy_metrics(
    waits: list[float], copies: list[float], lag_samples: list[float],
    wall: float, cpu: float, total_bytes: int,
) -> dict[str, Any]:
    return {
        "thread_wait_p50_ms": round(_percentile(waits, 0.50) * 1000.0, 4),
        "thread_wait_p95_ms": round(_percentile(waits, 0.95) * 1000.0, 4),
        "copy_p50_ms": round(_percentile(copies, 0.50) * 1000.0, 4),
        "copy_p95_ms": round(_percentile(copies, 0.95) * 1000.0, 4),
        "event_loop_lag_max_ms": round(max(lag_samples or [0.0]) * 1000.0, 4),
        "event_loop_lag_p95_ms": round(
            _percentile(lag_samples or [0.0], 0.95) * 1000.0, 4
        ),
        "wall_seconds": round(wall, 6),
        "throughput_mb_s": round(total_bytes / max(wall, 1e-9) / MIB, 3),
        "cpu_seconds": round(cpu, 6),
        "peak_rss_bytes": _peak_rss_bytes(),
        "hash_bytes_total": total_bytes,
        "logical_read_bytes_total": total_bytes,
    }


async def _measure_cancel_wait(size: int) -> float:
    data = (_PATTERN * (size // len(_PATTERN) + 1))[:size]
    reader = _SlowReader(data, 0.05)
    checksum = "sha256:" + hashlib.sha256(data).hexdigest()

    def slow_copy() -> None:
        with tempfile.TemporaryDirectory(prefix="cancel-measure-") as scratch:
            copy_stream_to_temp(
                Path(scratch) / "copy.tmp", reader, expected_size=size, expected_checksum=checksum,
            )

    worker = asyncio.create_task(asyncio.to_thread(slow_copy))

    async def wait_for_copy() -> None:
        await asyncio.shield(worker)

    waiter = asyncio.create_task(wait_for_copy())
    await asyncio.sleep(0.02)
    started = time.perf_counter()
    waiter.cancel()
    await asyncio.wait({waiter})
    elapsed = (time.perf_counter() - started) * 1000.0
    if not waiter.cancelled():
        waiter.result()
        raise RuntimeError("copy completed before cancellation probe")
    await worker
    return elapsed


async def _compare_concurrency(
    files: list[tuple[Path, Path, int, str]], concurrency: int,
) -> dict[str, Any]:
    baseline = await _run_concurrent_copies(files, concurrency=1)
    concurrent = await _run_concurrent_copies(files, concurrency=concurrency)
    cancel_wait_ms = await _measure_cancel_wait(2 * MIB)
    tail_ratio = concurrent["p95_ms"] / max(baseline["p95_ms"], 0.001)
    throughput_gain = concurrent["throughput_mb_s"] / max(
        baseline["throughput_mb_s"], 0.001
    )
    contention = bool(
        tail_ratio >= CONTENTION_TAIL_RATIO
        and throughput_gain < CONTENTION_THROUGHPUT_GAIN
    )
    return {
        "baseline": baseline,
        "concurrent": concurrent,
        "cancel_wait_ms": round(cancel_wait_ms, 3),
        "cancel_exits_await_promptly": cancel_wait_ms < 250.0,
        "p95_tail_ratio": round(tail_ratio, 3),
        "throughput_gain": round(throughput_gain, 3),
        "contention_detected": contention,
        "gate": {
            "tail_ratio": CONTENTION_TAIL_RATIO,
            "max_throughput_gain_when_tail_high": CONTENTION_THROUGHPUT_GAIN,
        },
        "decision": (
            "review_limiter_required"
            if contention
            else "keep_asyncio_to_thread_no_limiter"
        ),
    }


def measure_concurrency(
    work_dir: Path,
    *,
    large_bytes: int = 4 * MIB,
    large_files: int = DEFAULT_LARGE_FILES,
    small_bytes: int = DEFAULT_SMALL_BYTES,
    small_files: int = DEFAULT_SMALL_FILES,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> dict[str, Any]:
    if concurrency <= 0 or large_files < 0 or small_files < 0:
        raise ValueError("invalid concurrency workload")
    if large_files + small_files == 0:
        raise ValueError("workload needs at least one file")
    files: list[tuple[Path, Path, int, str]] = []
    for name, count, size in (("large", large_files, large_bytes), ("small", small_files, small_bytes)):
        if not count:
            continue
        source = work_dir / "i04-sources" / f"{name}.bin"
        _write_source(source, size)
        checksum = checksum_file(source)
        for index in range(count):
            files.append((source, work_dir / f"i04-{name}-{index}.tmp", size, checksum))

    return {
        **asyncio.run(_compare_concurrency(files, concurrency)),
        "files": len(files),
        "large_files": large_files,
        "large_bytes": large_bytes,
        "small_files": small_files,
        "small_bytes": small_bytes,
        "lock_state": {
            "staging_holds_db_connection": False,
            "append_exception": (
                "append staging keeps pinned session + advisory lock by design (I06)"
            ),
        },
        "hash_passes_note": (
            "stage copy_stream_to_temp hashes once; full registration also hashes "
            "source in collect_outputs (2 passes total, I02 default)"
        ),
        "production_change": "none",
    }


async def _measure_pg_lease_roundtrip(
    database_url: str, *, samples: int = 20
) -> list[float]:
    import asyncpg  # type: ignore[import-untyped]

    dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    connection = await asyncpg.connect(dsn)
    timings: list[float] = []
    try:
        for index in range(samples):
            started = time.perf_counter()
            async with connection.transaction():
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"workspace-lease-measure-{index}",
                )
                await connection.fetchval("SELECT now() + interval '300 seconds'")
            timings.append(time.perf_counter() - started)
    finally:
        await connection.close()
    return timings


def _lease_boundary(database_url: str | None) -> dict[str, Any]:
    boundary: dict[str, Any] = {
        "measured": False,
        "reason": (
            "未配置 MUAD_CAPACITY_DATABASE_URL；真实 workspace_lease 往返需在验收栈/目标环境复跑"
        ),
        "mechanism": (
            "PG workspace + workspace_lease; maintenance uses FOR UPDATE SKIP LOCKED "
            "+ session advisory lock and WorkspaceLayout.data_ttl_seconds cutoff"
        ),
    }
    if not database_url:
        return boundary
    try:
        samples = asyncio.run(_measure_pg_lease_roundtrip(database_url))
    except Exception as exc:  # noqa: BLE001 - 测量失败只记录类型，不回显连接信息
        boundary["reason"] = f"database unavailable or query failed: {type(exc).__name__}"
        return boundary
    boundary.update(
        {
            "measured": True,
            "reason": None,
            "metric": "pg advisory-xact-lock + now() transaction roundtrip (lease proxy)",
            **_latency_summary(samples),
        }
    )
    return boundary


def _measure_scans(data_dir: Path, files: int, repeats: int) -> dict[str, Any]:
    samples: list[float] = []
    usage = None
    started_cpu = time.process_time()
    for _ in range(repeats):
        started = time.perf_counter()
        usage = scan_workspace_usage(data_dir)
        samples.append(time.perf_counter() - started)
    cpu_seconds = time.process_time() - started_cpu
    if usage is None:
        raise RuntimeError("shared tree scan produced no usage record")
    early_limit = max(1, files // 2)
    early = scan_workspace_usage(data_dir, file_limit=early_limit)
    return {
        "files": files,
        "bytes": usage.size_bytes,
        "file_count": usage.file_count,
        "scan_repeats": repeats,
        **_latency_summary(samples),
        "cpu_seconds": round(cpu_seconds, 6),
        "peak_rss_bytes": _peak_rss_bytes(),
        "file_limit_early_exit": {
            "limit": early_limit,
            "file_count": early.file_count,
            "truncated": early.truncated,
        },
    }


def _workspace_boundaries(
    layout: WorkspaceLayout, data_dir: Path, tenant_id: str, user_id: str, agent_a: str,
) -> dict[str, Any]:
    # 扫描一个含隐藏 draft 条目的兄弟目录不报错，但正式沙箱隐藏规则保持不变。
    (data_dir.parent / "skill-drafts").mkdir(parents=True, exist_ok=True)
    exec_one = layout.output_dir(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_a,
        execution_id="execution-1",
    )
    exec_two = layout.output_dir(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_a,
        execution_id="execution-2",
    )
    agent_b_data = layout.data_dir(tenant_id=tenant_id, user_id=user_id, agent_id="agent-b")
    return {
        "data_dir_shared_across_executions": (
            layout.data_dir(
                tenant_id=tenant_id, user_id=user_id, agent_id=agent_a
            )
            == data_dir
        ),
        "output_dir_isolated_per_execution": exec_one != exec_two,
        "cross_agent_data_distinct": agent_b_data != data_dir,
        "draft_entries_hidden_from_formal_sandbox": list(
            WORKSPACE_DRAFT_ENTRIES
        ),
        "ttl_seconds": layout.data_ttl_seconds,
        "ttl_policy_unchanged": True,
        "credential_visibility": (
            "平台/模型凭据按执行注入 session env/mounts，不写入共享 data/；策略未改动"
        ),
        "credential_isolation_unchanged": True,
    }


def measure_shared_tree(
    work_dir: Path,
    *,
    files: int = DEFAULT_SCAN_FILES,
    repeats: int = 10,
    database_url: str | None = None,
) -> dict[str, Any]:
    if files <= 0 or repeats <= 0:
        raise ValueError("files and repeats must be positive")
    root = work_dir / "shared-workspace"
    layout = WorkspaceLayout(
        root=root,
        quota_bytes=1024 * MIB,
        user_quota_bytes=2 * 1024 * MIB,
        file_limit=100_000,
        data_ttl_seconds=30 * 86400,
    )
    tenant_id, user_id, agent_a = "tenant-a", "user-1", "agent-a"
    data_dir = layout.data_dir(tenant_id=tenant_id, user_id=user_id, agent_id=agent_a)
    data_dir.mkdir(parents=True, exist_ok=True)
    for index in range(files):
        nested = data_dir / f"dir-{index % 10:02d}" / f"nested-{index % 3}"
        nested.mkdir(parents=True, exist_ok=True)
        # 每 10 个文件含一个较大的共享数据文件，其余为小文件。
        size = 64 * 1024 if index % 10 == 0 else 1024
        (nested / f"file-{index:04d}.bin").write_bytes(_PATTERN[:size])

    return {
        "root_shape": "tenant/user/agent/{data,outputs/<execution_id>}",
        **_measure_scans(data_dir, files, repeats),
        "boundaries": _workspace_boundaries(layout, data_dir, tenant_id, user_id, agent_a),
        "lease": _lease_boundary(database_url),
        "decision": "record_baseline_only_no_policy_change",
        "production_change": "none",
    }


def run_measurements(
    *,
    size: int = DEFAULT_SIZE_BYTES,
    repeats: int = DEFAULT_REPEATS,
    large_bytes: int = 4 * MIB,
    large_files: int = DEFAULT_LARGE_FILES,
    small_bytes: int = DEFAULT_SMALL_BYTES,
    small_files: int = DEFAULT_SMALL_FILES,
    concurrency: int = DEFAULT_CONCURRENCY,
    scan_files: int = DEFAULT_SCAN_FILES,
    staging_dir: Path | None = None,
    database_url: str | None = None,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="muad-long-io-") as temp:
        work_dir = Path(temp)
        return {
            "environment": {
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "chunk_bytes": STREAM_CHUNK_BYTES,
                "target_nfs_verified": False,
            },
            "i03_copy": measure_copy_strategies(
                work_dir,
                size=size,
                repeats=repeats,
                staging_dir=staging_dir,
            ),
            "i04_concurrency": measure_concurrency(
                work_dir,
                large_bytes=large_bytes,
                large_files=large_files,
                small_bytes=small_bytes,
                small_files=small_files,
                concurrency=concurrency,
            ),
            "i07_shared_tree": measure_shared_tree(
                work_dir, files=scan_files, database_url=database_url
            ),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=float, default=16.0)
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--large-bytes", type=int, default=4 * MIB)
    parser.add_argument("--large-files", type=int, default=DEFAULT_LARGE_FILES)
    parser.add_argument("--small-bytes", type=int, default=DEFAULT_SMALL_BYTES)
    parser.add_argument("--small-files", type=int, default=DEFAULT_SMALL_FILES)
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--scan-files", type=int, default=DEFAULT_SCAN_FILES)
    parser.add_argument("--staging-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument(
        "--database-url",
        default=os.environ.get("MUAD_CAPACITY_DATABASE_URL"),
        help="可选：验收栈 PG URL，用于测量真实 lease 事务往返；不落盘/不回显",
    )
    args = parser.parse_args(argv)
    report = run_measurements(
        size=int(args.size_mib * MIB),
        repeats=args.repeats,
        large_bytes=args.large_bytes,
        large_files=args.large_files,
        small_bytes=args.small_bytes,
        small_files=args.small_files,
        concurrency=args.concurrency,
        scan_files=args.scan_files,
        staging_dir=args.staging_dir,
        database_url=args.database_url,
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out is not None:
        args.json_out.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
