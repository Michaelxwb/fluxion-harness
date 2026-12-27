"""Worker 指标目录（design 11-audit-observability §3.5 / docs/09 §6.3）。

两个出口共用同一进程内计数：

- 结构化 `metric` 日志（V1 既有链路，`metric/amount/total`，跨进程聚合由部署层按日志求和）；
- api-kit 进程内注册表 → 真实 HTTP `GET /metrics`（Prometheus 文本，供 OTel/监控抓取）。

指标不进入业务 Console，也不作为业务审计事实源（权威数据在 PostgreSQL）。
label 只含任务类型/状态、技能键、投递状态与维护节拍结局；不得包含 Secret、凭据、消息正文或资源 ID（UUID）。
"""

from __future__ import annotations

import math
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Final, Literal

from fastapi import FastAPI
from muad_agent_core.adjudication.metrics import ADJUDICATION_DECISIONS_METRIC
from muad_agent_core.model.model_images import ModelImageOutcome
from muad_api import declare_metric, inc_counter, install_metrics, set_gauge
from muad_logging import get_logger

logger = get_logger("muad_agent_worker.metrics")

_counters: Counter[str] = Counter()

TASKS_METRIC: Final = "tasks_total"
TASK_QUEUE_DEPTH_METRIC: Final = "task_queue_depth"
TASK_RECLAIM_METRIC: Final = "task_reclaim_total"
TASK_LEASE_EXPIRED_METRIC: Final = "task_lease_expired_total"
#: 维护（回收）节拍结局：`ok` / `failed`——单次失败不静默，也不杀死独立维护循环（TASK-095）。
MAINTENANCE_METRIC: Final = "worker_maintenance_total"
SCHEDULED_FIRE_METRIC: Final = "scheduled_fire_total"
SCHEDULED_MISFIRE_METRIC: Final = "scheduled_misfire_total"
DELIVERY_METRIC: Final = "delivery_total"
#: 投递细粒度计数归口到本目录（此前散在 `delivery/service.py`，目录里看不到，无流量不暴露）。
DELIVERY_ATTEMPT_METRIC: Final = "delivery_attempt_total"
DELIVERY_FAILED_METRIC: Final = "delivery_failed_total"
#: 产物引用解析不到（404）：退文本形态的计数——**看得见**才不会被当成"本来就没产物"。
DELIVERY_ARTIFACT_GONE_METRIC: Final = "delivery_artifact_gone_total"
#: Task outbox 因平台设置不可用而推迟：不消耗 attempts，必须与真实发送失败分开可见。
MESSAGE_OUTBOX_SETTINGS_FAILURES_METRIC: Final = "message_outbox_settings_failures_total"
#: Skill 沙箱执行结局：与 Runtime 同口径（source/status），Worker 侧单独目录可见。
SKILL_EXECUTION_METRIC: Final = "skill_execution_total"
#: Skill READY 缓存准备预编译结局（status=PRECOMPILED/DEGRADED/SKIPPED）。
SKILL_PRECOMPILE_METRIC: Final = "skill_precompile_total"
#: FEAT-19 进程级批量心跳：tick 结局 / 处理条目数 / 存储操作次数（mode/status/kind 均封闭）。
TASK_BATCH_TICK_METRIC: Final = "task_batch_tick_total"
TASK_BATCH_ENTRIES_METRIC: Final = "task_batch_entries_total"
TASK_BATCH_OPS_METRIC: Final = "task_batch_ops_total"
SANDBOX_OUTPUT_LIMIT_METRIC: Final = "sandbox_output_limit_total"
#: 输出根链被 symlink/越界拒绝：不登记 artifact，但必须可见。
SKILL_OUTPUT_PATH_INVALID_METRIC: Final = "skill_output_path_invalid_total"
SANDBOX_TIMEOUT_METRIC: Final = "sandbox_timeout_total"
#: 取平台设置快照的失败计数在**调用方**侧（Console 端点不可达时 Console 收不到请求）。
PLATFORM_SETTINGS_FETCH_METRIC: Final = "platform_settings_fetch_total"
#: workspace 维护循环结局（TASK-013 指标目录；TASK-006 清理实现消费）。
WORKSPACE_CLEANUP_METRIC: Final = "workspace_cleanup_total"
#: workspace 配额拒绝（无 label：拒绝本身就是唯一维度，资源 ID 不进 label）。
WORKSPACE_QUOTA_REJECTED_METRIC: Final = "workspace_quota_rejected_total"
#: Agentic 上下文压缩结局：`layer` 是触发/降级的层（`"*"` 表示整条链失败），`status` 是
#: FIRED/FAILED/SKIPPED。压缩失败一律退化为"不压缩"，但**必须看得见**（RULE-04）。
CONTEXT_COMPACTION_METRIC: Final = "context_compaction_total"
#: 失败证据构造/脱敏/裁剪降级（无 label；降级后终态仍须写入，但必须可见）。
TASK_FAILURE_EVIDENCE_DEGRADED_METRIC: Final = "task_failure_evidence_degraded_total"

#: 清理状态（封闭枚举）；SCANNED 记扫描批次，DELETED/SKIPPED/FAILED 记逐目录结局。
WorkspaceCleanupStatus = Literal["SCANNED", "DELETED", "SKIPPED", "FAILED"]

COUNTER: Final = "counter"
GAUGE: Final = "gauge"
HISTOGRAM: Final = "histogram"

#: 时长桶上界（秒）：与 Runtime `record_latency` 同口径（累计语义，样本 <= 上界进桶）。
LATENCY_BUCKETS_SECONDS: Final = (
    0.0005,
    0.001,
    0.002,
    0.005,
    0.01,
    0.02,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    30.0,
)
#: 结构化日志 extra 白名单：仅非密钥定位 ID、reason/code、版本与计数。
#: 禁止 payload/prompt/key/secret/body/route_id 等内部身份或正文。
SCHEDULE_LOG_FIELDS: Final = frozenset(
    {
        "tenant_id",
        "schedule_id",
        "revision_id",
        "fire_id",
        "execution_id",
        "task_id",
        "trace_id",
        "deployment_id",
        "credential_id",
        "reason",
        "code",
        "error_type",
        "admission_code",
        "admission_error_code",
        "permanent",
        "skip_reason",
        "outcome",
        "status",
        "expected_revision",
        "actual_revision",
        "slots_consumed",
        "missed_count",
        "entry_count",
        "attempt",
        "duration_ms",
        "loop",
        "runner",
        "source",
    }
)


def structured_log_fields(**fields: object) -> dict[str, str | int | float | bool]:
    """构造可安全写入结构化日志的 extra：键闭集、原始标量、单行且限长。"""
    unknown = sorted(set(fields) - SCHEDULE_LOG_FIELDS)
    if unknown:
        raise ValueError(f"log fields are not allowlisted: {', '.join(unknown)}")
    result: dict[str, str | int | float | bool] = {}
    for name, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            result[name] = value
        elif isinstance(value, int):
            result[name] = value
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"log field {name} must be finite")
            result[name] = value
        elif isinstance(value, str):
            if "\n" in value or "\r" in value:
                raise ValueError(f"log field {name} must be a single line")
            result[name] = value[:256]
        else:
            raise ValueError(f"log field {name} must be a scalar")
    return result

# --- scheduled-task-v2 调度执行面（design §3.5.12） ---------------------------------------
#: ACTIVE Schedule 数（gauge）：调度面当前工作量。
SCHEDULE_ACTIVE_COUNT_METRIC: Final = "schedule_active_count"
#: NEEDS_ATTENTION Schedule 数（gauge）：永久依赖错误后等用户修复，长期非零要告警。
SCHEDULE_NEEDS_ATTENTION_COUNT_METRIC: Final = "schedule_needs_attention_count"
#: 计划槽到调度扫描的延迟（gauge，秒）：最近一次处理到的 due Schedule 的迟到量。
SCHEDULE_DUE_LAG_SECONDS_METRIC: Final = "schedule_due_lag_seconds"
#: 真正建出 Execution 的 Fire 数（counter）；被跳过/准入失败的 Fire 不冒充产出。
SCHEDULE_FIRE_CREATED_METRIC: Final = "schedule_fire_created_total"
#: `(tenant_id, schedule_id, scheduled_at)` 唯一约束拦下的重复 Fire（counter）。
SCHEDULE_FIRE_DUPLICATE_METRIC: Final = "schedule_fire_duplicate_total"
#: Fire 跳过数（counter，label `reason` 为封闭 `SkipReason`：QUOTA/OVERLAP/MISFIRE）。
SCHEDULE_FIRE_SKIPPED_METRIC: Final = "schedule_fire_skipped_total"
#: 准入失败数（counter，label `reason` 为目录错误码：SKILL_NOT_FOUND/…）。
SCHEDULE_ADMISSION_FAILED_METRIC: Final = "schedule_admission_failed_total"
#: Draft/Confirm 调度预检结局（counter，label `status`/`mode`/`code`）。
SCHEDULE_PREFLIGHT_METRIC: Final = "schedule_preflight_total"
#: Confirm 在创建 Schedule 前被拒绝（counter，label `code`）。
SCHEDULE_CONFIRM_BLOCKED_METRIC: Final = "schedule_confirm_blocked_total"
#: 时区/规则解析失败（counter）：坏 TZDB 输入必须可见，不能只在日志里。
SCHEDULE_TIMEZONE_ERROR_METRIC: Final = "schedule_timezone_resolution_error_total"
#: 一次 Fire 准入的最终结局（counter，label `status` 为封闭结局）。
SCHEDULE_ADMISSION_METRIC: Final = "schedule_admission_total"
#: 准入耗时延迟桶族（累计桶 + sum + count，支持 P95/P99）。
SCHEDULE_ADMISSION_DURATION_SECONDS: Final = "schedule_admission_duration_seconds"
#: 写事务发现租约已丢失/被接管（counter，无 label）。
SCHEDULE_FIRE_LEASE_LOST_METRIC: Final = "schedule_fire_lease_lost_total"
#: 坏 Schedule 行被转待处理的原因（counter，label `reason` 封闭）。
SCHEDULE_INVALID_STATE_METRIC: Final = "schedule_invalid_state_total"
#: 预检拒绝但事务内已恢复允许，零写入复用 lease 重走准入（counter）。
SCHEDULE_PRECHECK_RACED_METRIC: Final = "schedule_precheck_raced_total"
#: 批量领取 Schedule 的结局（counter，label `outcome` 封闭）。
SCHEDULE_FIRE_CLAIM_METRIC: Final = "schedule_fire_claim_total"
#: 维护循环协调动作（counter，label `source`/`outcome` 封闭）；与业务扫描分开。
MAINTENANCE_LEADER_COORDINATION_METRIC: Final = "maintenance_leader_coordination_total"
#: 实际维护业务扫描（counter，label `loop`/`runner` 封闭）；runner 区分 redis/pg_fallback。
MAINTENANCE_SCAN_METRIC: Final = "maintenance_scan_total"
#: 调度历史/Draft 保留清理计数（counter，label `kind` 封闭）。
SCHEDULE_RETENTION_METRIC: Final = "schedule_retention_total"
RetentionKind = Literal[
    "executions",
    "fires",
    "events",
    "drafts_expired",
    "drafts_deleted",
    "draft_submissions_detached",
]
OUTPUT_REGISTRATION_LATENCY_SECONDS: Final = "output_registration_latency_seconds"
_LATENCY_FAMILIES: Final[tuple[tuple[str, tuple[str, ...], str], ...]] = (
    (
        SCHEDULE_ADMISSION_DURATION_SECONDS,
        (),
        "Schedule fire admission duration in seconds (cumulative buckets)",
    ),
    (
        OUTPUT_REGISTRATION_LATENCY_SECONDS,
        ("stage",),
        "Output registration latency split by stage",
    ),
    (
        "document_parse_seconds",
        ("stage",),
        "Document extraction queue and parse duration split by stage",
    ),
)
_LATENCY_CATALOG: Final[tuple[tuple[str, str, tuple[str, ...], str], ...]] = tuple(
    (name, HISTOGRAM, labels, help_text) for name, labels, help_text in _LATENCY_FAMILIES
)
#: Execution 耗时（gauge，秒；label `type` 为 SKILL/BATCH）：api-kit 只有 counter/gauge，
#: 不引入 histogram；每个终态样本覆盖前值，分布由部署层抓取周期决定。
TASK_EXECUTION_DURATION_SECONDS_METRIC: Final = "task_execution_duration_seconds"
#: 等待用户回答 / 等待外部结果的 Execution 数（gauge）：任务中心积压的直接观测面。
TASK_WAITING_HUMAN_COUNT_METRIC: Final = "task_waiting_human_count"
TASK_WAITING_EXTERNAL_COUNT_METRIC: Final = "task_waiting_external_count"
#: Human 问题超时收尾数（counter）：E-07 的失败面必须可对账。
TASK_HUMAN_TIMEOUT_METRIC: Final = "task_human_timeout_total"
#: 最近一次成功组装的 Snapshot 字节数（gauge）：大小上限告警的来源（RISK-15）。
TASK_SNAPSHOT_BYTES_METRIC: Final = "task_snapshot_bytes"
#: ASYNC Skill operation 提交结局（counter，label `status`：SUBMITTED/SUBMIT_FAILED）。
TASK_ASYNC_OPERATION_METRIC: Final = "task_async_operation_total"
OUTPUT_REGISTRATION_METRIC: Final = "output_registration_total"
OUTPUT_REGISTRATION_BYTES_METRIC: Final = "output_registration_bytes_total"
OUTPUT_HASH_BYTES_METRIC: Final = "output_hash_bytes_total"
OUTPUT_LOGICAL_READ_BYTES_METRIC: Final = "output_logical_read_bytes_total"
DOCUMENT_PARSE_METRIC: Final = "document_parse_total"
DOCUMENT_PARSE_INFLIGHT_METRIC: Final = "document_parse_inflight"
#: Web pull surface 的任务中心查询数（counter）：读取量，与投递无关。
TASK_QUERY_ONLY_METRIC: Final = "task_query_only_total"
#: 领取与 deadline 收尾的既有计数（此前只有裸名字、未进目录，`/metrics` 无流量时看不到）。
TASK_CLAIM_METRIC: Final = "task_claim_total"
TASK_DEADLINE_EXCEEDED_METRIC: Final = "task_deadline_exceeded_total"
#: 任务通道审核裁决落库结局（counter，label `status`：ok/conflict/failed/inconsistent）：
#: 落库是旁路，失败必须可见（不能静默丢审核事实）。
TOOL_CALL_AUDIT_METRIC: Final = "tool_call_audit_total"

# --- 独立后台循环监督（design §4.1 / §4.2） ----------------------------------------------
#: 每个独立循环每轮的结局（counter，label `loop` 为封闭循环名、`status` 为 ok/failed）。
WORKER_LOOP_TICK_METRIC: Final = "worker_loop_tick_total"
#: 超过自身节拍允许的停顿（counter，label `loop`）：循环还活着但不能前进。
WORKER_LOOP_STALE_METRIC: Final = "worker_loop_stale_total"
#: 监督器重启次数（counter，label `loop`）：崩溃或停顿后已重启。
WORKER_LOOP_RESTART_METRIC: Final = "worker_loop_restart_total"

#: 进程内循环心跳：`loop_tick_age()` 由监督器读取；不导出样本（避免把时间戳写进 label）。
_loop_ticks: dict[str, float] = {}

# 目录：(指标名, 类型, label 名, help)。安装时声明，使 `/metrics` 无流量时也暴露完整目录。
CATALOG: Final[tuple[tuple[str, str, tuple[str, ...], str], ...]] = (
    ("model_images_total", COUNTER, ("outcome",), "Model image processing by outcome"),
    ("runtime_result_dispatch_total", COUNTER, ("status",), "Durable result dispatch outcomes"),
    ("task_hint_degraded_total", COUNTER, ("status",), "Redis task hint degradations"),
    (TASKS_METRIC, COUNTER, ("type", "status"), "Task executions by task type and terminal status"),
    (TASK_CLAIM_METRIC, COUNTER, (), "Tasks claimed for execution"),
    (TASK_DEADLINE_EXCEEDED_METRIC, COUNTER, (), "Tasks failed because their deadline passed"),
    (TASK_QUEUE_DEPTH_METRIC, GAUGE, (), "Claimable tasks observed at the last claim poll"),
    (TASK_RECLAIM_METRIC, COUNTER, (), "Tasks requeued after their lease expired"),
    (TASK_LEASE_EXPIRED_METRIC, COUNTER, (), "Expired leases observed by the reclaimer"),
    (SCHEDULED_FIRE_METRIC, COUNTER, ("status",), "Schedule fires by outcome"),
    (SCHEDULED_MISFIRE_METRIC, COUNTER, (), "Schedules skipped for missing their fire time"),
    (SCHEDULE_ACTIVE_COUNT_METRIC, GAUGE, (), "Schedules currently ACTIVE"),
    (
        SCHEDULE_NEEDS_ATTENTION_COUNT_METRIC,
        GAUGE,
        (),
        "Schedules waiting for user repair after a permanent admission failure",
    ),
    (SCHEDULE_DUE_LAG_SECONDS_METRIC, GAUGE, (), "Plan slot to scheduler scan lag in seconds"),
    (SCHEDULE_FIRE_CREATED_METRIC, COUNTER, (), "Fires that created an execution"),
    (SCHEDULE_FIRE_DUPLICATE_METRIC, COUNTER, (), "Duplicate fires rejected by the occurrence key"),
    (
        SCHEDULE_FIRE_SKIPPED_METRIC,
        COUNTER,
        ("reason",),
        "Skipped fires by closed skip reason",
    ),
    (
        SCHEDULE_ADMISSION_FAILED_METRIC,
        COUNTER,
        ("reason",),
        "Fires rejected by admission by catalog error code",
    ),
    (
        SCHEDULE_PREFLIGHT_METRIC,
        COUNTER,
        ("status", "mode", "code"),
        "Draft and Confirm dispatch preflight outcomes",
    ),
    (
        SCHEDULE_CONFIRM_BLOCKED_METRIC,
        COUNTER,
        ("code",),
        "Confirm requests rejected before creating a Schedule",
    ),
    (
        SCHEDULE_TIMEZONE_ERROR_METRIC,
        COUNTER,
        (),
        "Schedule recurrence rules rejected because their timezone/rule could not resolve",
    ),
    (
        TASK_EXECUTION_DURATION_SECONDS_METRIC,
        GAUGE,
        ("type",),
        "Latest terminal task execution duration in seconds by task type",
    ),
    (TASK_WAITING_HUMAN_COUNT_METRIC, GAUGE, (), "Executions currently WAITING_HUMAN"),
    (TASK_WAITING_EXTERNAL_COUNT_METRIC, GAUGE, (), "Executions currently WAITING_EXTERNAL"),
    (TASK_HUMAN_TIMEOUT_METRIC, COUNTER, (), "Human interactions closed by their deadline"),
    (TASK_SNAPSHOT_BYTES_METRIC, GAUGE, (), "Bytes of the latest assembled execution snapshot"),
    (
        TASK_ASYNC_OPERATION_METRIC,
        COUNTER,
        ("status",),
        "ASYNC tool operation submissions by outcome",
    ),
    (TASK_QUERY_ONLY_METRIC, COUNTER, (), "Task-center query requests served"),
    (
        TOOL_CALL_AUDIT_METRIC,
        COUNTER,
        ("status",),
        "Task-channel adjudication audit writes by outcome (ok/conflict/failed/inconsistent)",
    ),
    (WORKER_LOOP_TICK_METRIC, COUNTER, ("loop", "status"), "Independent loop ticks by outcome"),
    (
        WORKER_LOOP_STALE_METRIC,
        COUNTER,
        ("loop",),
        "Independent loops found stalled past their own cadence",
    ),
    (
        WORKER_LOOP_RESTART_METRIC,
        COUNTER,
        ("loop",),
        "Independent loops restarted after a crash or stall",
    ),
    (DELIVERY_METRIC, COUNTER, ("status",), "Deliveries by resulting delivery status"),
    (DELIVERY_ATTEMPT_METRIC, COUNTER, (), "Delivery attempts started (reserve plus send)"),
    (DELIVERY_FAILED_METRIC, COUNTER, (), "Deliveries failed terminally or abandoned"),
    (
        DELIVERY_ARTIFACT_GONE_METRIC,
        COUNTER,
        (),
        "Deliveries downgraded because the artifact reference is gone",
    ),
    (
        MESSAGE_OUTBOX_SETTINGS_FAILURES_METRIC,
        COUNTER,
        (),
        "Task outbox deliveries deferred because platform settings were unavailable",
    ),
    (MAINTENANCE_METRIC, COUNTER, ("status",), "Worker maintenance (reclaim) ticks by outcome (ok/failed)"),
    (
        PLATFORM_SETTINGS_FETCH_METRIC,
        COUNTER,
        ("caller", "result"),
        "Platform settings snapshot fetches by caller and result (ok/failed)",
    ),
    (
        SKILL_EXECUTION_METRIC,
        COUNTER,
        ("source", "status"),
        "Skill sandbox executions by skill source and outcome",
    ),
    (
        SANDBOX_OUTPUT_LIMIT_METRIC,
        COUNTER,
        ("source", "status"),
        "Skill executions terminated or rejected by an output limit",
    ),
    (
        SKILL_OUTPUT_PATH_INVALID_METRIC,
        COUNTER,
        ("source", "status"),
        "Skill outputs rejected because the output path chain is unsafe",
    ),
    (
        SANDBOX_TIMEOUT_METRIC,
        COUNTER,
        ("source",),
        "Skill executions terminated by the sandbox timeout",
    ),
    (
        WORKSPACE_CLEANUP_METRIC,
        COUNTER,
        ("status",),
        "Workspace maintenance outcomes by status (scanned/deleted/skipped/failed)",
    ),
    (
        WORKSPACE_QUOTA_REJECTED_METRIC,
        COUNTER,
        (),
        "Workspace acquisitions rejected by quota",
    ),
    (
        CONTEXT_COMPACTION_METRIC,
        COUNTER,
        ("layer", "status"),
        "Agentic context compaction by layer and outcome (fired/failed/skipped)",
    ),
    (
        ADJUDICATION_DECISIONS_METRIC,
        COUNTER,
        ("risk_level", "decision", "skip_reason"),
        "Command adjudication decisions by risk level, decision and skip reason",
    ),
    (
        TASK_FAILURE_EVIDENCE_DEGRADED_METRIC,
        COUNTER,
        (),
        "Task failure evidence construction degraded to empty evidence",
    ),
    (
        SCHEDULE_ADMISSION_METRIC,
        COUNTER,
        ("status",),
        "Schedule fire admission outcomes by closed status",
    ),
    (
        SCHEDULE_FIRE_LEASE_LOST_METRIC,
        COUNTER,
        (),
        "Schedule fire write fences rejected because the lease was lost",
    ),
    (
        SCHEDULE_INVALID_STATE_METRIC,
        COUNTER,
        ("reason",),
        "Invalid schedule rows moved to attention by closed reason",
    ),
    (
        SCHEDULE_PRECHECK_RACED_METRIC,
        COUNTER,
        (),
        "Precheck rejects that raced back to allowed and reused the claim",
    ),
    (
        SCHEDULE_FIRE_CLAIM_METRIC,
        COUNTER,
        ("outcome",),
        "Schedule fire lease claims by outcome",
    ),
    (
        MAINTENANCE_LEADER_COORDINATION_METRIC,
        COUNTER,
        ("source", "outcome"),
        "Maintenance leadership coordination actions by source and outcome",
    ),
    (
        MAINTENANCE_SCAN_METRIC,
        COUNTER,
        ("loop", "runner"),
        "Maintenance business scans by loop and executing runner",
    ),
    (
        SCHEDULE_RETENTION_METRIC,
        COUNTER,
        ("kind",),
        "Schedule history and draft retention counts by closed kind",
    ),
    (
        OUTPUT_REGISTRATION_METRIC,
        COUNTER,
        ("stage", "status"),
        "Output registration stages by bounded stage and outcome",
    ),
    (
        OUTPUT_REGISTRATION_BYTES_METRIC,
        COUNTER,
        ("stage",),
        "Output registration bytes counted by stage (collect/stage/publish)",
    ),
    (
        OUTPUT_HASH_BYTES_METRIC,
        COUNTER,
        ("stage",),
        "Actual bytes hashed during output registration by stage",
    ),
    (
        OUTPUT_LOGICAL_READ_BYTES_METRIC,
        COUNTER,
        ("stage",),
        "Logical bytes read during output registration by stage",
    ),
    (
        DOCUMENT_PARSE_METRIC,
        COUNTER,
        ("status",),
        "Document extraction outcomes by closed status (SUCCESS/FAILED/CANCELLED)",
    ),
    ("document_parse_stuck", GAUGE, (), "Outstanding abandoned parser threads"),
    (
        DOCUMENT_PARSE_INFLIGHT_METRIC,
        GAUGE,
        (),
        "Document extractions currently queued or running",
    ),
    (
        SKILL_PRECOMPILE_METRIC,
        COUNTER,
        ("status",),
        "Skill cache precompile outcomes by closed status (PRECOMPILED/DEGRADED/SKIPPED)",
    ),
    (
        TASK_BATCH_TICK_METRIC,
        COUNTER,
        ("mode", "status"),
        "Process tick batcher heartbeat outcomes by closed mode and status",
    ),
    (
        TASK_BATCH_ENTRIES_METRIC,
        COUNTER,
        ("mode",),
        "Entries processed by process tick batcher heartbeat mode",
    ),
    (
        TASK_BATCH_OPS_METRIC,
        COUNTER,
        ("mode", "kind"),
        "Storage operations issued by process tick batcher heartbeat mode and backend",
    ),
) + _LATENCY_CATALOG


def increment(name: str, amount: int = 1) -> None:
    if amount <= 0:
        raise ValueError("metric increment must be positive")
    _counters[name] += amount
    logger.info(
        "metric",
        extra={"metric": name, "amount": amount, "total": _counters[name]},
    )
    inc_counter(name, amount)


def value(name: str) -> int:
    return _counters[name]


def record_model_images(outcome: ModelImageOutcome, count: int = 1) -> None:
    record_counter("model_images_total", count, {"outcome": outcome})


def record_counter(
    name: str, amount: float = 1.0, labels: Mapping[str, str] | None = None
) -> None:
    """累加一次带 label 的目录计数（非结局语义，如批量条目/操作次数）。"""
    if amount > 0:
        inc_counter(name, amount, labels)


def record_outcome(name: str, status: str, labels: Mapping[str, str] | None = None) -> None:
    """按 `{status}` 记一次带 label 的目录计数（label 只进 `/metrics` 注册表）。"""
    inc_counter(name, 1, {**(labels or {}), "status": status})


def record_gauge(name: str, amount: float, labels: Mapping[str, str] | None = None) -> None:
    set_gauge(name, amount, labels)


def _bound_suffix(bound: float) -> str:
    """桶上界 → 指标名后缀（`500us`/`50ms`/`1s`，与 Runtime 同口径）。"""
    if bound < 1.0:
        micros = round(bound * 1_000_000)
        return f"{micros // 1000}ms" if micros % 1000 == 0 else f"{micros}us"
    return f"{bound:g}s"


def record_latency(
    name: str, seconds: float, labels: Mapping[str, str] | None = None
) -> None:
    """记一次时长：累计桶 `<name>_le_<上界>` + `<name>_sum` + `<name>_count`。"""
    value = max(0.0, float(seconds))
    base = dict(labels or {})
    for bound in LATENCY_BUCKETS_SECONDS:
        if value <= bound:
            inc_counter(f"{name}_le_{_bound_suffix(bound)}", 1, base)
    inc_counter(f"{name}_sum", value, base)
    inc_counter(f"{name}_count", 1, base)


def record_label(name: str, label: str, value: str) -> None:
    """记一次只带**一个**自定义 label 的目录计数（如 `reason`）；label 名与值都必须封闭。"""
    inc_counter(name, 1, {label: value})


def record_maintenance_coordination(source: str, outcome: str) -> None:
    """记一次维护 leader 协调动作（Redis / PG try-lock / unlock）；与业务扫描分开。"""
    inc_counter(
        MAINTENANCE_LEADER_COORDINATION_METRIC,
        1,
        {"source": source, "outcome": outcome},
    )


def record_maintenance_scan(loop: str, runner: str) -> None:
    """记一次真实维护业务扫描及执行者（redis / pg_fallback 闭集）。"""
    inc_counter(MAINTENANCE_SCAN_METRIC, 1, {"loop": loop, "runner": runner})


def record_schedule_retention(kind: RetentionKind, amount: int = 1) -> None:
    """记一次有界保留清理计数（kind 为封闭枚举，不含租户/资源 ID）。"""
    if amount <= 0:
        return
    inc_counter(SCHEDULE_RETENTION_METRIC, amount, {"kind": kind})


def record_workspace_cleanup(status: WorkspaceCleanupStatus, amount: int = 1) -> None:
    """记一次 workspace 维护结局；label 只取封闭状态，不含路径/租户/资源 ID。"""
    if amount < 0:
        raise ValueError("workspace cleanup metric amount must not be negative")
    if amount == 0:
        return
    inc_counter(WORKSPACE_CLEANUP_METRIC, amount, {"status": status})


def record_workspace_quota_rejected() -> None:
    """记一次配额拒绝：拒绝必须可见，不能静默截断/跳过。"""
    inc_counter(WORKSPACE_QUOTA_REJECTED_METRIC, 1)


_document_parse_inflight = 0


def record_document_parse(event: str, duration_ms: float, queue_ms: float) -> None:
    """A09 shared extractor observer: bounded doc-parse queue/run/outcome metrics."""
    global _document_parse_inflight
    if event == "READ":
        record_latency("document_parse_seconds", duration_ms / 1000, {"stage": "read"})
        return
    if event == "STUCK":
        set_gauge("document_parse_stuck", duration_ms)
        return
    if event == "STARTED":
        _document_parse_inflight += 1
        set_gauge(DOCUMENT_PARSE_INFLIGHT_METRIC, _document_parse_inflight)
        return
    _document_parse_inflight = max(0, _document_parse_inflight - 1)
    set_gauge(DOCUMENT_PARSE_INFLIGHT_METRIC, _document_parse_inflight)
    status = event if event in {"SUCCESS", "FAILED", "CANCELLED"} else "FAILED"
    record_outcome(DOCUMENT_PARSE_METRIC, status)
    if status == "SUCCESS":
        record_latency("document_parse_seconds", max(0.0, queue_ms) / 1000.0, {"stage": "queue"})
        record_latency("document_parse_seconds", max(0.0, duration_ms) / 1000.0, {"stage": "run"})


def record_output_registration(
    stage: str,
    status: str,
    *,
    amount: float = 0.0,
    duration_seconds: float | None = None,
    hash_bytes: float = 0.0,
    logical_read_bytes: float = 0.0,
) -> None:
    """输出登记分段计数/字节/耗时（Worker 侧）。"""
    inc_counter(OUTPUT_REGISTRATION_METRIC, 1, {"stage": stage, "status": status})
    if amount:
        inc_counter(OUTPUT_REGISTRATION_BYTES_METRIC, amount, {"stage": stage})
    if hash_bytes:
        inc_counter(OUTPUT_HASH_BYTES_METRIC, hash_bytes, {"stage": stage})
    if logical_read_bytes:
        inc_counter(
            OUTPUT_LOGICAL_READ_BYTES_METRIC, logical_read_bytes, {"stage": stage}
        )
    if duration_seconds is not None:
        record_latency(
            OUTPUT_REGISTRATION_LATENCY_SECONDS, duration_seconds, {"stage": stage}
        )


def record_loop_tick(name: str, status: str) -> None:
    """记一次独立循环的节拍：`status` 只取 ok/failed，`name` 是封闭循环名。"""
    mark_loop_progress(name)
    inc_counter(WORKER_LOOP_TICK_METRIC, 1, {"loop": name, "status": status})


@contextmanager
def waiting_for_capacity(name: str) -> Iterator[None]:
    """A full pool waits only on slot completion. No query or synthetic tick is needed."""
    _loop_ticks.pop(name, None)
    try:
        yield
    finally:
        mark_loop_progress(name)


def mark_loop_progress(name: str) -> None:
    """Start, resume or complete a unit of work without double-counting its round."""
    _loop_ticks[name] = time.monotonic()


def loop_tick_age(name: str) -> float | None:
    """自上次心跳以来的秒数；从未启动返回 `None`（监督器据此只记录、不判断停顿）。"""
    started = _loop_ticks.get(name)
    return None if started is None else time.monotonic() - started


def install_worker_metrics(app: FastAPI) -> None:
    """声明目录并注册真实 HTTP `GET /metrics`（复用 api-kit 进程内注册表）。"""
    for name, kind, _labels, help_text in CATALOG:
        declare_metric(name, kind, help=help_text)
    install_metrics(app)
