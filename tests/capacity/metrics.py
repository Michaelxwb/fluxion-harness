"""容量验收指标采集（TASK-109；设计 §2.5 验收条件 / §3.7 配置契约 / §4.3 分层验收与报告）。

三条真实来源，全部不做替身：

1. **Prometheus 文本**：四单元真实 `GET /metrics`（api-kit 进程内注册表 → 真实 HTTP 文本），
   本模块只做严格解析与增量对账；坏行/非有限值/未闭合 label 一律显式失败，不静默回 0。
2. **PostgreSQL**：连接数、锁（含等待）、WAL 增长、库大小、事务/死锁/临时字节与
   `runtime.run_record` 的持久状态分布（受理/等待/执行并发）。查询一律参数化，租户谓词显式。
3. **分位数**：最近秩（nearest-rank）定义，可复算；空样本显式失败 —— 没有样本就不给数字。

所有对外结构都是 typed dataclass；错误消息不回带凭据/连接串原文。
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TypedDict

import asyncpg
import httpx

from scripts.probe_runtime_pg import (
    PgDelta,
    PgEdge,
    PgMonitor,
    PgSampleError,
    PgWindow,
    pg_connection,
    pg_delta,
    pg_monitor,
    top_statements,
)
from tests.acceptance.capacity.stack import run_async

__all__ = [
    "METRICS_PATH",
    "OPEN_RUN_STATUSES",
    "TERMINAL_RUN_STATUSES",
    "LatencySummary",
    "MetricsError",
    "PgActivity",
    "PgMeasurement",
    "PostgresMetrics",
    "PostgresRate",
    "PostgresSnapshot",
    "StatementStat",
    "PrometheusSample",
    "RunState",
    "UnitMetricsSnapshot",
    "aggregate_metric_deltas",
    "artifact_bytes",
    "metric_deltas",
    "parse_prometheus_text",
    "percentile",
    "scrape_unit_metrics",
    "summarize_latencies",
]

METRICS_PATH = "/metrics"
#: 非终态 Run 状态（与 `RunStatus` 的活跃集合同源；受理/等待/执行并发的分母）。
OPEN_RUN_STATUSES: tuple[str, ...] = ("CREATED", "RUNNING", "WAITING_TOOL", "WAITING_INPUT")
#: 终态 Run 状态（控制探测等待份额归还的判定集）。
TERMINAL_RUN_STATUSES: tuple[str, ...] = ("COMPLETED", "FAILED", "CANCELLED")

_SAMPLE_LINE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?P<labels>\{(?:[^\"}]|\"(?:[^\"\\]|\\.)*\")*\})?"
    r"\s+(?P<value>\S+)"
    r"(?:\s+-?\d+)?$"
)
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')
_ESCAPES = {"\\": "\\", '"': '"', "n": "\n"}


class MetricsError(RuntimeError):
    """指标采集/解析失败：坏输入、空样本、不可达的 `/metrics` 或缺失的 SQL 结果。"""


# --------------------------------------------------------------------------------------
# Prometheus 文本：严格解析 + 增量对账
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PrometheusSample:
    name: str
    labels: Mapping[str, str]
    value: float

    @property
    def key(self) -> str:
        """规范样本键：label 按名排序（与 Prometheus 文本输出的稳定序一致）。"""
        if not self.labels:
            return self.name
        rendered = ",".join(f'{name}="{value}"' for name, value in sorted(self.labels.items()))
        return f"{self.name}{{{rendered}}}"


@dataclass(frozen=True, slots=True)
class UnitMetricsSnapshot:
    """一个单元一次真实 `/metrics` 抓取；`samples` 保持文本顺序。"""

    unit: str
    base_url: str
    scraped_at: float
    samples: tuple[PrometheusSample, ...]

    def values(self) -> Mapping[str, float]:
        return {sample.key: sample.value for sample in self.samples}

    def value(self, key: str) -> float:
        """按规范键取值；序列不存在即显式失败（不伪造 0）。"""
        values = self.values()
        if key not in values:
            raise MetricsError(f"{self.unit} 的 /metrics 缺少样本 {key}")
        return values[key]


def _unescape(raw: str) -> str:
    result: list[str] = []
    escaped = False
    for char in raw:
        if escaped:
            if char not in _ESCAPES:
                raise MetricsError("Prometheus label 含未知转义序列")
            result.append(_ESCAPES[char])
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            result.append(char)
    if escaped:
        raise MetricsError("Prometheus label 以孤立反斜杠结尾")
    return "".join(result)


def _parse_labels(rendered: str | None, *, source: str, line_number: int) -> Mapping[str, str]:
    if rendered is None:
        return {}
    inner = rendered[1:-1]
    if not inner:
        return {}
    labels: dict[str, str] = {}
    position = 0
    for match in _LABEL.finditer(inner):
        if match.start() != position:
            raise MetricsError(f"{source}:{line_number} 的 label 段无法解析")
        name, raw_value = match.group(1), match.group(2)
        if name in labels:
            raise MetricsError(f"{source}:{line_number} 的 label {name} 重复")
        labels[name] = _unescape(raw_value)
        position = match.end()
        if position < len(inner):
            if inner[position] != ",":
                raise MetricsError(f"{source}:{line_number} 的 label 分隔符非法")
            position += 1
    if position != len(inner):
        raise MetricsError(f"{source}:{line_number} 的 label 段无法解析")
    return labels


def parse_prometheus_text(text: str, *, source: str) -> tuple[PrometheusSample, ...]:
    """严格解析 Prometheus 文本：注释/空行跳过，坏行、重复序列、非有限值显式失败。

    空文本是失败（真实 `/metrics` 始终声明目录）—— 不回"零样本"让调用方误以为指标为零。
    """
    if not text.strip():
        raise MetricsError(f"{source} 的 /metrics 文本为空：没有可用样本")
    samples: list[PrometheusSample] = []
    seen: set[str] = set()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE_LINE.match(line)
        if match is None:
            raise MetricsError(f"{source}:{line_number} 不是合法样本行")
        try:
            value = float(match.group("value"))
        except ValueError as exc:
            raise MetricsError(f"{source}:{line_number} 的样本值不是数字") from exc
        if not math.isfinite(value):
            raise MetricsError(f"{source}:{line_number} 的样本值不是有限数")
        sample = PrometheusSample(
            name=match.group("name"),
            labels=_parse_labels(match.group("labels"), source=source, line_number=line_number),
            value=value,
        )
        if sample.key in seen:
            raise MetricsError(f"{source}:{line_number} 的样本 {sample.key} 重复出现")
        seen.add(sample.key)
        samples.append(sample)
    return tuple(samples)


def scrape_unit_metrics(
    client: httpx.Client, *, unit: str, base_url: str
) -> UnitMetricsSnapshot:
    """真实 HTTP 抓取一个单元的 `/metrics`；非 200/传输错误显式失败（不静默降级）。"""
    url = f"{base_url}{METRICS_PATH}"
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise MetricsError(f"{unit} 的 /metrics 抓取失败（{url}）：{type(exc).__name__}") from exc
    if response.status_code != 200:
        raise MetricsError(f"{unit} 的 /metrics 返回 {response.status_code}（{url}）")
    return UnitMetricsSnapshot(
        unit=unit,
        base_url=base_url,
        scraped_at=time.monotonic(),
        samples=parse_prometheus_text(response.text, source=url),
    )


def metric_deltas(before: UnitMetricsSnapshot, after: UnitMetricsSnapshot) -> Mapping[str, float]:
    """同一单元两次抓取的差值；某侧缺失的序列按计数器零值处理（序列出现前的取值就是 0）。

    两侧必须是同一单元：跨单元对账没有意义，直接拒绝。
    """
    if before.unit != after.unit:
        raise MetricsError(f"跨单元对账被拒：{before.unit} vs {after.unit}")
    before_values, after_values = before.values(), after.values()
    keys = set(before_values) | set(after_values)
    return {key: after_values.get(key, 0.0) - before_values.get(key, 0.0) for key in sorted(keys)}


def aggregate_metric_deltas(
    before: Sequence[UnitMetricsSnapshot],
    after: Sequence[UnitMetricsSnapshot],
) -> Mapping[str, float]:
    """多副本单元的增量：按副本地址对齐，逐副本求差后按样本键汇总。

    同一单元的每个副本各自维护进程内计数器（`run_admission_total` 等）；只有把各副本的
    增量相加，才能与入口代理分流后的总受理数对账。副本集合在前后两次抓取间必须一致：
    中途换端口/增减副本会让对账失去同一口径，显式失败而不是静默漏算。
    """
    if not before or not after:
        raise MetricsError("多副本增量对账缺少抓取快照")
    unit = before[0].unit
    if any(snapshot.unit != unit for snapshot in before) or any(
        snapshot.unit != unit for snapshot in after
    ):
        raise MetricsError("跨单元对账被拒：多副本快照必须属于同一单元")
    before_by_url = {snapshot.base_url: snapshot for snapshot in before}
    after_by_url = {snapshot.base_url: snapshot for snapshot in after}
    if len(before_by_url) != len(before) or len(after_by_url) != len(after):
        raise MetricsError(f"{unit} 的 /metrics 抓取出现重复副本地址")
    missing = sorted(set(before_by_url) - set(after_by_url))
    added = sorted(set(after_by_url) - set(before_by_url))
    if missing or added:
        raise MetricsError(f"{unit} 的副本集合在两次抓取间变化：missing={missing} added={added}")
    totals: dict[str, float] = {}
    for base_url, snapshot in before_by_url.items():
        for key, value in metric_deltas(snapshot, after_by_url[base_url]).items():
            totals[key] = totals.get(key, 0.0) + value
    return totals


# --------------------------------------------------------------------------------------
# 分位数：最近秩，可复算
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LatencySummary:
    count: int
    p50: float
    p95: float
    p99: float
    maximum: float


def percentile(samples: Sequence[float], quantile: float) -> float:
    """最近秩分位数：`rank = ceil(q × n)`（1-based），返回该秩的样本值。

    空样本或 `q ∉ (0, 1]` 显式失败 —— 没有样本就不给数字，不用 0 冒充。
    """
    if not samples:
        raise MetricsError("分位数需要至少一个样本")
    if not 0.0 < quantile <= 1.0:
        raise MetricsError(f"分位必须落在 (0, 1]，收到 {quantile!r}")
    ordered = sorted(float(sample) for sample in samples)
    rank = max(1, math.ceil(quantile * len(ordered)))
    return ordered[rank - 1]


def summarize_latencies(samples: Sequence[float]) -> LatencySummary:
    """P50/P95/P99/max 摘要（同一最近秩口径）；空样本显式失败。"""
    if not samples:
        raise MetricsError("延迟摘要需要至少一个样本")
    return LatencySummary(
        count=len(samples),
        p50=percentile(samples, 0.50),
        p95=percentile(samples, 0.95),
        p99=percentile(samples, 0.99),
        maximum=max(float(sample) for sample in samples),
    )


# --------------------------------------------------------------------------------------
# PostgreSQL：连接/锁/WAL/库大小/运行状态并发
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunState:
    """一个 Run 的真实持久状态（控制面探测取证用）。"""

    status: str
    cancel_requested: bool
    queue_stage: str | None
    error_code: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PgActivity:
    """窗内仅由监控库采到的业务库活动，保留 PG 时钟供窗外回放。"""

    server_time: datetime
    observed_at: float
    connections_total: int
    connections_active: int
    locks_granted: int
    locks_waiting: int
    connections_idle: int
    connections_idle_in_transaction: int
    connections_waiting: int
    idle_in_tx_queries: tuple[tuple[str, float], ...] = ()  # 只保存 query_id 与事务年龄。


@dataclass(frozen=True, slots=True, kw_only=True)
class PostgresSnapshot(PgActivity):
    """一侧统计边界与对应窗外的租户状态、事件行数和表大小。"""

    edge: PgEdge
    database_bytes: int
    runs_by_status: Mapping[str, int]
    waiting_runs: int
    running_runs: int
    event_rows: int
    event_bytes: int

    @property
    def open_runs(self) -> int:
        return sum(self.runs_by_status.get(status, 0) for status in OPEN_RUN_STATUSES)

    @property
    def idle_connections_outside_transaction(self) -> int:
        return self.connections_idle

    @property
    def state_buckets_total(self) -> int:
        return self.connections_idle + self.connections_idle_in_transaction + self.connections_active


@dataclass(frozen=True, slots=True)
class PostgresRate:
    """实际统计窗速率；WAL 覆盖整个实例，其他计数按目标库或租户。"""

    elapsed_sec: float
    commits_per_sec: float
    wal_bytes_per_sec: float
    event_rows_per_sec: float
    connections_delta: int
    delta: PgDelta


@dataclass(frozen=True, slots=True)
class StatementStat:
    """单库聚合，只导出指纹。"""

    query_id: int | None
    calls: int
    total_exec_ms: float
    mean_exec_ms: float
    plans: int
    total_plan_ms: float
    shared_blks_hit: int
    shared_blks_read: int
    temp_blks_read: int
    temp_blks_written: int
    wal_bytes: int


def postgres_rate(before: PostgresSnapshot, after: PostgresSnapshot) -> PostgresRate:
    try:
        delta = pg_delta(before.edge, after.edge)
    except PgSampleError as exc:
        raise MetricsError(str(exc)) from exc
    elapsed = after.edge.observed_at - before.edge.observed_at
    events = after.event_rows - before.event_rows
    if events < 0:
        raise MetricsError("采样期间事件行数倒退")
    return PostgresRate(
        elapsed_sec=elapsed,
        commits_per_sec=delta.counters.xact_commit / elapsed,
        wal_bytes_per_sec=delta.counters.wal_instance_bytes / elapsed,
        event_rows_per_sec=events / elapsed,
        connections_delta=after.connections_total - before.connections_total,
        delta=delta,
    )


@dataclass(frozen=True, slots=True)
class FailedPgWindow:
    """失败轮保留已采到的边界与脱敏原因，原异常仍向调用方传播。"""

    before: PgEdge | None
    after: PgEdge | None
    started_at: float | None
    finished_at: float | None
    reason: str


@dataclass(slots=True)
class PgMeasurement:
    monitor: PgMonitor
    before: PostgresSnapshot
    started_at: float
    finished_at: float | None = None
    after: PostgresSnapshot | None = None

    def window(self) -> PgWindow:
        if self.finished_at is None or self.after is None:
            raise MetricsError("PG 采样尚未闭窗")
        return PgWindow(self.before.edge, self.started_at, self.finished_at, self.after.edge)


class _RunPayload(TypedDict):
    runs_by_status: Mapping[str, int]
    waiting_runs: int
    running_runs: int
    event_rows: int
    event_bytes: int
    database_bytes: int


@dataclass(frozen=True, slots=True)
class RunConcurrency:
    admitted: int
    waiting: int
    running: int


def artifact_bytes(root: Path) -> int:
    """共享卷的真实磁盘占用（逐文件求和；根不存在时显式失败）。"""
    if not root.exists():
        raise MetricsError(f"共享卷根不存在：{root}")
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


class PostgresMetrics:
    """业务库仅在统计窗外核验；窗内独占同实例监控连接。"""

    def __init__(
        self, database_url: str, *, tenant_id: str, artifacts_root: Path | None = None,
        monitor_database: str = "postgres",
    ) -> None:
        self._database_url = database_url
        self._monitor_database = monitor_database
        self._tenant_id = tenant_id
        self._artifacts_root = artifacts_root
        self._measuring = False
        self.failed_windows: list[FailedPgWindow] = []

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def _require_outside(self) -> None:
        if self._measuring:
            raise MetricsError("PG 统计窗内禁止业务查询或重复开窗")

    def snapshot(self) -> PostgresSnapshot:
        self._require_outside()
        return run_async(self._snapshot)

    async def _snapshot(self) -> PostgresSnapshot:
        """单次窗外诊断，业务查询先结束，再读监控库。"""
        async with pg_monitor(self._database_url, self._monitor_database) as monitor:
            return await self._opening(monitor)

    @asynccontextmanager
    async def measure(
        self, *, business_connections: Sequence[asyncpg.Connection] | None = None,
    ) -> AsyncIterator[PgMeasurement]:
        """SQL 对照传入两侧可核对的业务连接，或在窗口边界关池并传空序列。"""
        self._require_outside()
        measurement: PgMeasurement | None = None
        closing_edge: PgEdge | None = None
        try:
            async with pg_monitor(self._database_url, self._monitor_database) as monitor:
                before = await self._opening(monitor, business_connections)
                self._measuring = True
                measurement = PgMeasurement(monitor, before, time.monotonic())
                try:
                    yield measurement
                finally:
                    if measurement.finished_at is None:
                        measurement.finished_at = time.monotonic()
                    activity = await self.sample(monitor)
                    closing_edge = await monitor.edge(business_connections=business_connections)
            # 先释放监控连接，再为窗外对账占用一个业务连接。
            self._measuring = False
            runs = await self._fetch_runs(before.edge.target_oid)
            measurement.after = PostgresSnapshot(**asdict(activity), edge=closing_edge, **runs)
            measurement.window().delta()
            postgres_rate(before, measurement.after)
        except BaseException as exc:
            self.failed_windows.append(
                FailedPgWindow(
                    before=measurement.before.edge if measurement else None,
                    after=closing_edge,
                    started_at=measurement.started_at if measurement else None,
                    finished_at=measurement.finished_at if measurement else None,
                    reason=str(exc) if isinstance(exc, PgSampleError) else type(exc).__name__,
                )
            )
            raise
        finally:
            self._measuring = False

    async def _opening(
        self, monitor: PgMonitor, business_connections: Sequence[asyncpg.Connection] | None = None,
    ) -> PostgresSnapshot:
        runs = await self._fetch_runs(monitor.target.oid)
        activity = await self.sample(monitor)
        edge = await monitor.edge(business_connections=business_connections)
        return PostgresSnapshot(**asdict(activity), edge=edge, **runs)

    async def sample(self, monitor: PgMonitor) -> PgActivity:
        """仅查活动与锁。按后端归属过滤也能捕获 database 为空的事务 ID 等待锁。"""
        target = monitor.target
        row = await monitor.connection.fetchrow(
            """
            WITH backends AS MATERIALIZED (
                SELECT pid, state, wait_event_type FROM pg_stat_activity
                 WHERE datname = $1 AND datid = $2
            ), locks AS (
                SELECT count(*) FILTER (WHERE granted) AS granted,
                       count(*) FILTER (WHERE NOT granted) AS waiting
                  FROM pg_locks JOIN backends USING (pid)
            )
            SELECT clock_timestamp() AS server_time,
                   count(*) AS connections_total,
                   count(*) FILTER (WHERE state = 'active') AS connections_active,
                   count(*) FILTER (WHERE state = 'idle') AS connections_idle,
                   count(*) FILTER (WHERE state LIKE 'idle in transaction%')
                       AS connections_idle_in_transaction,
                   count(*) FILTER (WHERE wait_event_type = 'Lock') AS connections_waiting,
                   (SELECT granted FROM locks) AS locks_granted,
                   (SELECT waiting FROM locks) AS locks_waiting
              FROM backends
            """,
            target.name, target.oid,
        )
        if row is None:
            raise MetricsError("缺少 PG 连接与锁采样")
        return PgActivity(
            observed_at=time.monotonic(), **dict(row),
            idle_in_tx_queries=await monitor.idle_transactions(20),
        )

    async def _fetch_runs(self, oid: int) -> _RunPayload:
        self._require_outside()
        async with pg_connection(self._database_url) as conn:
            runs = await conn.fetch(
                "SELECT status::text AS status, count(*) AS total, "
                "count(*) FILTER (WHERE queue_stage IS NOT NULL AND status IN ('CREATED','RUNNING')) "
                "AS waiting, count(*) FILTER (WHERE queue_stage IS NULL AND status = 'RUNNING') AS running "
                "FROM runtime.run_record WHERE tenant_id = $1 AND NOT is_deleted GROUP BY status",
                self._tenant_id,
            )
            sizes = await conn.fetchrow(
                "SELECT count(*) AS events, pg_database_size($2::oid) AS db_bytes, "
                "pg_total_relation_size('runtime.canonical_event') AS event_bytes "
                "FROM runtime.canonical_event WHERE tenant_id = $1 AND NOT is_deleted",
                self._tenant_id, oid,
            )
        if sizes is None:
            raise MetricsError("缺少业务库大小与租户事件计数")
        return {
            "runs_by_status": {str(row["status"]): int(row["total"]) for row in runs},
            "waiting_runs": sum(int(row["waiting"]) for row in runs),
            "running_runs": sum(int(row["running"]) for row in runs),
            "event_rows": int(sizes["events"]),
            "event_bytes": int(sizes["event_bytes"]),
            "database_bytes": int(sizes["db_bytes"]),
        }

    async def replay_runs(
        self, run_ids: Sequence[str], sample_times: Sequence[datetime],
    ) -> tuple[RunConcurrency, ...]:
        """闭窗后一次取租户内本轮阶段和终态，按 PG 采样时刻回放，不取事件正文。"""
        self._require_outside()
        if not sample_times:
            return ()
        async with pg_connection(self._database_url) as conn:
            rows = await conn.fetch(
                "SELECT run_id, create_time, CASE WHEN event_type = 'RUN_STAGE' "
                "THEN payload_json->>'stage' ELSE 'TERMINAL' END AS stage "
                "FROM runtime.canonical_event WHERE tenant_id = $1 AND NOT is_deleted "
                "AND run_id = ANY($2::uuid[]) AND (event_type = 'RUN_STAGE' "
                "OR stream_type IN ('run.completed', 'run.failed')) ORDER BY create_time, seq",
                self._tenant_id, list(run_ids),
            )
        active: dict[str, str] = {}
        values: list[RunConcurrency] = []
        index = 0
        for instant in sample_times:
            while index < len(rows) and rows[index]["create_time"] <= instant:
                row = rows[index]
                key, stage = str(row["run_id"]), str(row["stage"])
                if stage == "TERMINAL" or stage in TERMINAL_RUN_STATUSES:
                    active.pop(key, None)
                elif stage in (*OPEN_RUN_STATUSES, "WAITING_RUNTIME", "WAITING_MODEL"):
                    active[key] = stage
                else:
                    raise MetricsError("PG 回放遇到未知 Run 阶段")
                index += 1
            values.append(RunConcurrency(
                admitted=len(active),
                waiting=sum(stage in ("WAITING_RUNTIME", "WAITING_MODEL") for stage in active.values()),
                running=sum(stage == "RUNNING" for stage in active.values()),
            ))
        return tuple(values)

    async def terminal_facts(self, run_ids: Sequence[str]) -> dict[str, tuple[str, int]]:
        """单次闭窗对账，不查询正文。终态数独立于可见结果。"""
        self._require_outside()
        if not run_ids:
            return {}
        async with pg_connection(self._database_url) as conn:
            rows = await conn.fetch(
                "SELECT r.id, r.status, count(e.id) AS completed FROM runtime.run_record r "
                "LEFT JOIN runtime.canonical_event e ON e.run_id = r.id AND e.tenant_id = r.tenant_id "
                "AND NOT e.is_deleted AND e.event_type = 'RUN_COMPLETED' "
                "WHERE r.tenant_id = $1 AND r.id = ANY($2::uuid[]) AND NOT r.is_deleted "
                "GROUP BY r.id, r.status", self._tenant_id, list(run_ids),
            )
        return {str(row["id"]): (row["status"], row["completed"]) for row in rows}

    def run_state(self, run_id: str) -> RunState | None:
        self._require_outside()
        return run_async(lambda: self._run_state(run_id))

    async def _run_state(self, run_id: str) -> RunState | None:
        async with pg_connection(self._database_url) as conn:
            row = await conn.fetchrow(
                "SELECT status::text AS status, cancel_requested, queue_stage, error_code "
                "FROM runtime.run_record WHERE id = $1::uuid AND tenant_id = $2 AND NOT is_deleted",
                run_id, self._tenant_id,
            )
        return RunState(**dict(row)) if row is not None else None

    def pg_stat_statements(self) -> tuple[StatementStat, ...] | None:
        self._require_outside()
        return run_async(self._pg_stat_statements)

    async def _pg_stat_statements(self) -> tuple[StatementStat, ...] | None:
        async with pg_monitor(self._database_url, self._monitor_database) as monitor:
            rows = await top_statements(monitor, limit=20, order_by="total")
        if rows is None:
            return None
        return tuple(
            StatementStat(
                query_id=row["queryid"], calls=int(row["calls"]),
                total_exec_ms=float(row["total_exec_time"]), mean_exec_ms=float(row["mean_exec_time"]),
                plans=int(row["plans"]), total_plan_ms=float(row["total_plan_time"]),
                shared_blks_hit=int(row["shared_blks_hit"]), shared_blks_read=int(row["shared_blks_read"]),
                temp_blks_read=int(row["temp_blks_read"]), temp_blks_written=int(row["temp_blks_written"]),
                wal_bytes=int(row["wal_bytes"]),
            )
            for row in rows
        )

    def artifact_bytes(self) -> int:
        if self._artifacts_root is None:
            raise MetricsError("未配置共享卷根：无法采集磁盘占用")
        return artifact_bytes(self._artifacts_root)
