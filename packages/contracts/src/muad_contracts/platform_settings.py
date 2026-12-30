"""平台设置文档的唯一 schema、默认值与跨字段联动校验（design §2.3.2 / ADR-10）。

整份文档按业务分组建模，memory 策略独立于压缩；字段、默认值与联动校验只在这里写一次，
Console 与三个执行服务共用。按 ADR-10，压缩分组 schema 由 `muad_agent_core.context.settings`
**整体迁移**至此（原模块已删除，不留 re-export 薄壳）。

本模块是**纯数据 + 纯校验**：不读环境变量、不碰数据库、不 import 任何 app 包。默认值只写一次——
改默认值即等于改后续新 Run/Task 的行为。压缩分组形状与既有 `CompactionSettings` 一致，Agent 级
`runtime_config.budget.compaction` 仍按 `merge_compaction_payload` 覆盖平台默认。

`compaction.summary.model_ref` 只做**主键引用**的**形状**校验（UUID）：本模块不引入任何平台默认
模型；模型是否存在/启用由保存事务的 service 结合租户判定（`RULE-model-001`）。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES
from .memory import MEMORY_MAX_BYTES, MEMORY_MAX_RECORDS

#: execution snapshot `policy_json` 里压缩配置所在的键（与 Task 快照的 `budget.compaction` 同结构）。
COMPACTION_POLICY_KEY = "compaction"

#: 记忆召回默认条数的上界（与 agent-runtime `memory_tools.RECALL_MAX_LIMIT` 同口径的容量上界）。
RECALL_MAX_LIMIT = 20
TASK_EXECUTION_TIMEOUT_MIN_SEC = 1
TASK_EXECUTION_TIMEOUT_MAX_SEC = 18000

#: 历史预算的 schema 绝对上限；部署最小窗口还会在保存/准入时进一步收紧。
HISTORY_BUDGET_TOKENS_MAX = 262144
#: 预算之外必须留给系统提示、工具目录、摘要前缀与模型输出的保守预留。
HISTORY_BUDGET_RESERVE_TOKENS = 4096
MIN_IDENTICAL_FAILURES = 2
MAX_IDENTICAL_FAILURES = 10


class PlatformSettingsError(ValueError):
    """非法平台设置文档。

    显式抛出而不是静默回落到默认值：设置文档是运维输入，悄悄用默认值会让"改错了键名/改出了
    非法组合"完全无从发现（fail-closed）。
    """


@dataclass(frozen=True, slots=True)
class PlatformSettingsSnapshot:
    """一次读取的修订与原始文档。完整文档按调用方的业务边界解析。"""

    revision: int
    settings: Mapping[str, object] = field(default_factory=dict)

    @classmethod
    def from_fields(cls, *, revision: object, settings: object) -> PlatformSettingsSnapshot:
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise PlatformSettingsError("invalid settings revision")
        if not isinstance(settings, dict):
            raise PlatformSettingsError("invalid settings document")
        return cls(revision=revision, settings=settings)


class PlatformSettingsClient(Protocol):
    """在业务操作边界读取一次设置，失败向调用方报告。"""

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot: ...


class NullPlatformSettingsClient:
    """仅供明确无设置源的调用方使用。真实读取失败时不得切换到空对象。"""

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(revision=0)


class CompactionConfigError(PlatformSettingsError):
    """非法压缩配置。

    保留既有异常类型：调用方仍可 `except CompactionConfigError`；它同时是
    `PlatformSettingsError` 的子类，整份设置文档的校验统一以父类兜底。
    """


@dataclass(frozen=True, slots=True)
class ToolResultSettings:
    """工具结果外置阈值；整轮预算与预览由运行时按固定规则派生。"""

    persist_threshold_bytes: int = 8 * 1024


@dataclass(frozen=True, slots=True)
class SummarySettings:
    """摘要层（FEAT-04）；默认关，开启时必须给出 `model_ref`。"""

    enabled: bool = False
    model_ref: str | None = None


@dataclass(frozen=True, slots=True)
class CompactionSettings:
    history_budget_tokens: int = 16384
    tool_result: ToolResultSettings = field(default_factory=ToolResultSettings)
    summary: SummarySettings = field(default_factory=SummarySettings)


@dataclass(frozen=True, slots=True)
class AgentSettings:
    """Agent 执行预算（ADR-07）。"""

    max_turns: int = 20
    max_tool_calls: int = 30
    deadline_ms: int = 3_600_000
    max_model_retries: int = 3
    #: 同一 (工具, 错误码, 失败层) 失败累计（含交替）达到该次数即停止 Run：防止模型对
    #: 确定性失败反复尝试，让用户误以为卡住。成功的同一工具调用清零计数。
    max_identical_failures: int = MIN_IDENTICAL_FAILURES


@dataclass(frozen=True, slots=True)
class TaskSettings:
    """任务默认与投递节拍；并发不得超过环境项 `batch_platform_limit`。"""

    default_deadline_hours: int = 24
    execution_timeout_sec: int = field(
        default=3600,
        metadata={
            "minimum": TASK_EXECUTION_TIMEOUT_MIN_SEC,
            "maximum": TASK_EXECUTION_TIMEOUT_MAX_SEC,
            "unit": "seconds",
        },
    )
    max_attempts: int = 5
    batch_max_concurrency: int = 8
    misfire_grace_sec: int = 60
    delivery_max_attempts: int = 5
    delivery_backoff_base_sec: int = 5


@dataclass(frozen=True, slots=True)
class MemoryPolicySettings:
    """记忆事实、请求预算和后台提炼策略；新 Run 一次冻结。"""

    write_enabled: bool = True
    max_injected_memories: int = 10
    max_injected_bytes: int = 2048
    max_recall_bytes: int = 4096
    recall_default_limit: int = 10
    inject_inferred: bool = False
    task_state_injection_enabled: bool = True
    max_entries_per_user: int = 200
    max_memory_bytes_per_user: int = 65536
    ttl_days_user: int = 0
    ttl_days_agent: int = 30
    ttl_days_task_state: int = 7
    consolidation_enabled: bool = True
    consolidation_min_user_messages: int = 1
    consolidation_max_input_bytes: int = 32768
    consolidation_max_output_tokens: int = 1024
    consolidation_timeout_sec: int = 30
    consolidation_max_candidates: int = 8
    consolidation_max_attempts: int = 2
    consolidation_retry_delay_sec: int = 5
    consolidation_lease_sec: int = 60


MEMORY_SETTING_BOUNDS: dict[str, tuple[int, int]] = {
    "max_injected_memories": (0, 20),
    "max_injected_bytes": (0, 16384),
    "max_recall_bytes": (1, 16384),
    "recall_default_limit": (0, RECALL_MAX_LIMIT),
    "max_entries_per_user": (1, MEMORY_MAX_RECORDS),
    "max_memory_bytes_per_user": (1024, MEMORY_MAX_BYTES),
    "ttl_days_user": (0, 3650),
    "ttl_days_agent": (1, 365),
    "ttl_days_task_state": (1, 90),
    "consolidation_min_user_messages": (1, 100),
    "consolidation_max_input_bytes": (1024, 131072),
    "consolidation_max_output_tokens": (128, 4096),
    "consolidation_timeout_sec": (1, 120),
    "consolidation_max_candidates": (1, 20),
    "consolidation_max_attempts": (1, 3),
    "consolidation_retry_delay_sec": (1, 60),
    "consolidation_lease_sec": (16, 300),
}


@dataclass(frozen=True, slots=True)
class ArtifactSettings:
    """产物保留与清理规模。"""

    retention_days: int = 30
    max_archive_files: int = 2000
    cleanup_batch_size: int = 500


@dataclass(frozen=True, slots=True)
class AuthSettings:
    """认证策略：口令长度、失败锁定与会话时长（Cookie `Max-Age` 同源）。"""

    min_password_length: int = 12
    max_failed_attempts: int = 5
    lock_duration_minutes: int = 15
    session_ttl_hours: int = 12


@dataclass(frozen=True, slots=True)
class LocaleSettings:
    """默认语言、IANA 时区与工作日日历。"""

    default_locale: str = DEFAULT_LOCALE
    default_timezone: str = "Asia/Shanghai"
    #: ISO 3166-1 alpha-2；`holidays` 的离线国家/地区日历。
    workday_calendar: str = "CN"


@dataclass(frozen=True, slots=True)
class ImSettings:
    """IM 回复生命周期内的展示节拍与入站附件聚合窗口。"""

    #: 状态行与计时器的刷新节拍。与正文合并窗口共用「同一会话 30 条/分钟」的额度，
    #: 所以两者都取 2s（≈30 帧/分钟的上限，靠出站侧的最小时距兜底）。
    progress_interval_sec: float = field(default=2.0, metadata={"minimum": 1.0, "unit": "seconds"})
    #: 同一路由成员全部就绪后的静默时间，受当前阶段剩余时间约束。
    inbound_batch_quiet_ms: int = field(
        default=300,
        metadata={"minimum": 100, "maximum": 2000, "unit": "ms"},
    )
    #: 无法确定是否指本条消息时，短暂等待可能随文字到来的首个附件。
    inbound_batch_max_wait_ms: int = field(
        default=5000,
        metadata={"minimum": 500, "maximum": 30000, "unit": "ms"},
    )
    #: 明确需要随附文件时用于首帧等待，首个媒体到达后另计一次排队和取件期限。
    inbound_batch_media_wait_ms: int = field(
        default=30000,
        metadata={"minimum": 500, "maximum": 60000, "unit": "ms"},
    )
    #: “逐个读取”等没有指定数量的多件请求需要等待后续媒体帧。
    inbound_batch_multi_quiet_ms: int = field(
        default=1500,
        metadata={"minimum": 100, "maximum": 5000, "unit": "ms"},
    )
    #: 单批最多附件数；达到上限后停止接收，超限整批拒绝并提示分批。
    inbound_batch_max_attachments: int = field(
        default=5,
        metadata={"minimum": 1, "maximum": 20},
    )


@dataclass(frozen=True, slots=True)
class McpSettings:
    """MCP 接入规模默认；连接参数仍留 MCP 页面。"""

    max_tools_per_server: int = 200


@dataclass(frozen=True, slots=True)
class CapacitySettings:
    """租户/用户共享准入上限与新 Run 冻结的等待预算，范围由字段元信息唯一声明。"""

    max_open_runs_per_tenant: int = field(default=2000, metadata={"minimum": 2, "maximum": 100000})
    max_open_runs_per_user: int = field(default=2, metadata={"minimum": 2, "maximum": 100})
    queue_wait_timeout_sec: int = field(
        default=60,
        metadata={"minimum": 1, "maximum": 3600, "unit": "seconds"},
    )
    model_wait_timeout_sec: int = field(
        default=30,
        metadata={"minimum": 1, "maximum": 600, "unit": "seconds"},
    )


@dataclass(frozen=True, slots=True)
class ModelPoolSettings:
    """新 Run/job 冻结的分配策略；不声明或放大供方实际额度。"""

    dispatch_epoch_sec: int = field(
        default=60,
        metadata={"minimum": 10, "maximum": 3600, "unit": "seconds"},
    )
    input_estimate_multiplier: float = field(default=1.25, metadata={"minimum": 1, "maximum": 4})
    interactive_weight: int = field(default=8, metadata={"minimum": 1, "maximum": 100})
    background_weight: int = field(default=1, metadata={"minimum": 1, "maximum": 100})
    aging_interval_sec: int = field(
        default=30,
        metadata={"minimum": 1, "maximum": 300, "unit": "seconds"},
    )


@dataclass(frozen=True, slots=True)
class WebchatSettings:
    """首签/交换、输入、历史和重连默认；部署硬预算由调用方独立注入。"""

    access_ttl_days: int = field(default=30, metadata={"minimum": 1, "maximum": 365, "unit": "days"})
    session_ttl_hours: int = field(default=12, metadata={"minimum": 1, "maximum": 24, "unit": "hours"})
    text_max_bytes: int = field(default=65536, metadata={"minimum": 1, "maximum": 1048576, "unit": "bytes"})
    upload_max_bytes: int = field(default=52428800, metadata={"minimum": 1, "unit": "bytes"})
    upload_max_per_message: int = field(default=5, metadata={"minimum": 1, "maximum": 20})
    upload_staging_ttl_sec: int = field(
        default=86400,
        metadata={"minimum": 60, "maximum": 604800, "unit": "seconds"},
    )
    history_page_size: int = field(default=50, metadata={"minimum": 1, "maximum": 100})
    notification_poll_sec: float = field(
        default=5.0,
        metadata={"minimum": 1, "maximum": 60, "unit": "seconds"},
    )
    reconnect_base_ms: int = field(default=500, metadata={"minimum": 100, "maximum": 5000, "unit": "ms"})
    reconnect_cap_ms: int = field(default=30000, metadata={"minimum": 1000, "maximum": 120000, "unit": "ms"})
    reconnect_max_attempts: int = field(default=10, metadata={"minimum": 1, "maximum": 100})
    stream_replay_retention_hours: int = field(
        default=24,
        metadata={"minimum": 1, "maximum": 168, "unit": "hours"},
    )
    notification_retention_days: int = field(
        default=30,
        metadata={"minimum": 1, "maximum": 365, "unit": "days"},
    )
    history_retention_days: int = field(default=0, metadata={"minimum": 0, "maximum": 3650, "unit": "days"})
    #: 单个 (tenant,user,agent,入口) 的活跃会话上限；达上限时自动归档最旧且无活跃 Run 的会话。
    max_conversations_per_entry: int = field(
        default=50,
        metadata={"minimum": 1, "maximum": 1000},
    )
    #: 会话保留期：超过 `last_message_at` 的行不再出现在历史列表、不可继续；0 = 永不过期。
    conversation_retention_days: int = field(
        default=30,
        metadata={"minimum": 0, "maximum": 3650, "unit": "days"},
    )


@dataclass(frozen=True, slots=True)
class LearningSettings:
    """学习链路：检索门控、经验生成与自动激活策略（新 Run 冻结）。"""

    learning_enabled: bool = False
    signal_detection_enabled: bool = True
    retrieval_min_score: float = 0.35
    retrieval_preference_items: int = 3
    retrieval_preference_bytes: int = 512
    experience_min_success_runs: int = 3
    experience_auto_activate: list[str] = field(default_factory=lambda: ["PROCEDURE", "FAILURE_PATTERN"])
    experience_trial_runs: int = 20
    experience_trial_max_regression: float = 0.05
    verification_max_attempts: int = 2
    eval_min_improvement: float = 0.05
    eval_min_cases: int = 10
    eval_max_cases: int = 50
    eval_max_items_per_case: int = 10


@dataclass(frozen=True, slots=True)
class EgressSettings:
    """Tenant-administered public egress rules.

    `rules_json` is the versioned Console form value. Each item contains origin,
    method, path_template, target_instance_id, route_id, max_requests,
    window_seconds/window_requests and max_inflight.
    """

    enabled: bool = False
    rules_json: str = "[]"


@dataclass(frozen=True, slots=True)
class ScheduleSettings:
    """调度配额、保留与确认时效（design §3.5.11）。

    值的唯一权威在这里；使用方（Draft/确认、每次 Fire admission、后续清理）在各自的操作边界
    读一次并冻结，执行热路径不重复取设置。范围的唯一声明是字段元信息（`minimum`/`maximum`），
    Console catalog 与跨字段联动校验都从这里派生。
    """

    max_schedules_per_user: int = field(default=50, metadata={"minimum": 1, "maximum": 1000})
    min_schedule_interval_sec: int = field(
        default=60,
        metadata={"minimum": 1, "maximum": 86400, "unit": "seconds"},
    )
    max_fires_per_day_per_user: int = field(default=500, metadata={"minimum": 1, "maximum": 100000})
    max_agentic_runs_per_day_per_user: int = field(default=100, metadata={"minimum": 1, "maximum": 10000})
    max_concurrent_agentic_executions_per_user: int = field(
        default=2, metadata={"minimum": 1, "maximum": 100}
    )
    max_fire_history_days: int = field(
        default=90,
        metadata={"minimum": 1, "maximum": 3650, "unit": "days"},
    )
    max_execution_history_days: int = field(
        default=90,
        metadata={"minimum": 1, "maximum": 3650, "unit": "days"},
    )
    max_draft_history_days: int = field(
        default=30,
        metadata={"minimum": 1, "maximum": 3650, "unit": "days"},
    )
    max_snapshot_bytes: int = field(
        default=262144,
        metadata={"minimum": 1024, "maximum": 1073741824, "unit": "bytes"},
    )
    #: Draft 确认有效期：`confirmed_at` 超过它视为过期（design §3.2.8）。
    confirmation_ttl_sec: int = field(
        default=900,
        metadata={"minimum": 30, "maximum": 86400, "unit": "seconds"},
    )


@dataclass(frozen=True, slots=True)
class PlatformSettings:
    """Console 与执行服务共用的整份平台设置文档。"""

    compaction: CompactionSettings = field(default_factory=CompactionSettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    task: TaskSettings = field(default_factory=TaskSettings)
    memory: MemoryPolicySettings = field(default_factory=MemoryPolicySettings)
    learning: LearningSettings = field(default_factory=LearningSettings)
    artifact: ArtifactSettings = field(default_factory=ArtifactSettings)
    auth: AuthSettings = field(default_factory=AuthSettings)
    locale: LocaleSettings = field(default_factory=LocaleSettings)
    im: ImSettings = field(default_factory=ImSettings)
    mcp: McpSettings = field(default_factory=McpSettings)
    capacity: CapacitySettings = field(default_factory=CapacitySettings)
    model_pool: ModelPoolSettings = field(default_factory=ModelPoolSettings)
    webchat: WebchatSettings = field(default_factory=WebchatSettings)
    egress: EgressSettings = field(default_factory=EgressSettings)
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)


_SECTIONS: dict[str, type] = {
    "tool_result": ToolResultSettings,
    "summary": SummarySettings,
}

_COMPACTION_SCALARS = ("history_budget_tokens",)

_GROUPS: dict[str, type] = {
    "agent": AgentSettings,
    "task": TaskSettings,
    "memory": MemoryPolicySettings,
    "learning": LearningSettings,
    "artifact": ArtifactSettings,
    "auth": AuthSettings,
    "locale": LocaleSettings,
    "im": ImSettings,
    "mcp": McpSettings,
    "capacity": CapacitySettings,
    "model_pool": ModelPoolSettings,
    "webchat": WebchatSettings,
    "egress": EgressSettings,
    "schedule": ScheduleSettings,
}


def default_compaction_settings() -> CompactionSettings:
    return CompactionSettings()


def default_platform_settings() -> PlatformSettings:
    return PlatformSettings()


def compaction_payload(settings: CompactionSettings) -> dict[str, Any]:
    """冻进 snapshot 的 JSON 形状（键序固定，便于逐键比对与 hash 稳定）。"""
    return {
        "history_budget_tokens": settings.history_budget_tokens,
        "tool_result": {
            "persist_threshold_bytes": settings.tool_result.persist_threshold_bytes,
        },
        "summary": {
            "enabled": settings.summary.enabled,
            "model_ref": settings.summary.model_ref,
        },
    }


def merge_compaction_payload(
    *,
    base: Mapping[str, Any] | None = None,
    override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按节逐键合并（不是整块替换）：`override` 没给的键回落 `base`，`base` 没给的回落默认。"""
    for payload in (base, override):
        if payload is not None:
            unknown = sorted(set(payload) - {*_SECTIONS, *_COMPACTION_SCALARS})
            if unknown:
                raise CompactionConfigError(f"compaction 含未知配置键: {', '.join(unknown)}")
    merged: dict[str, Any] = {}
    for name in (*_SECTIONS, *_COMPACTION_SCALARS):
        base_value = (base or {}).get(name)
        override_value = (override or {}).get(name)
        if name in _COMPACTION_SCALARS:
            if override_value is not None:
                merged[name] = override_value
            elif base_value is not None:
                merged[name] = base_value
            continue
        section: dict[str, Any] = {}
        if isinstance(base_value, Mapping):
            section.update(base_value)
        if isinstance(override_value, Mapping):
            section.update(override_value)
        if section:
            merged[name] = section
    return merged


def _coerce_section(
    name: str,
    raw: Any,
    cls: type,
    error: type[PlatformSettingsError] = CompactionConfigError,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise error(f"{name} 必须是对象，收到 {type(raw).__name__}")
    template = cls()
    allowed = {item.name for item in fields(cls)}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise error(f"{name} 含未知配置键: {', '.join(unknown)}")
    values: dict[str, Any] = {}
    for key, value in raw.items():
        reference = getattr(template, key)
        if isinstance(reference, bool):
            if not isinstance(value, bool):
                raise error(f"{name}.{key} 必须是布尔值")
        elif isinstance(reference, int):
            if isinstance(value, bool) or not isinstance(value, int):
                raise error(f"{name}.{key} 必须是整数")
        elif isinstance(reference, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise error(f"{name}.{key} 必须是数字")
        elif isinstance(reference, list):
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise error(f"{name}.{key} 必须是字符串列表")
        elif value is not None and not isinstance(value, str):
            raise error(f"{name}.{key} 必须是字符串或 null")
        values[key] = value
    return values


def parse_compaction_settings(payload: Mapping[str, Any] | None) -> CompactionSettings:
    """从（部分）JSON 覆盖解析出完整配置；任何非法输入都显式抛 `CompactionConfigError`。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise CompactionConfigError("compaction 必须是对象")
    unknown = sorted(set(payload) - {*_SECTIONS, *_COMPACTION_SCALARS})
    if unknown:
        raise CompactionConfigError(f"compaction 含未知配置键: {', '.join(unknown)}")

    kwargs: dict[str, Any] = {}
    for name, cls in _SECTIONS.items():
        if name in payload:
            kwargs[name] = cls(**_coerce_section(name, payload[name], cls))
    for name in _COMPACTION_SCALARS:
        if name not in payload:
            continue
        value = payload[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise CompactionConfigError(f"{name} 必须是整数")
        kwargs[name] = value

    settings = CompactionSettings(**kwargs)
    _validate(settings)
    return settings


def parse_platform_settings(
    payload: Mapping[str, Any] | None = None,
    *,
    batch_platform_limit: int | None = None,
    chat_message_hard_max_bytes: int | None = None,
    chat_upload_hard_max_bytes: int | None = None,
    model_context_window_min_tokens: int | None = None,
) -> PlatformSettings:
    """从（部分）JSON 解析出完整设置文档；任何非法输入显式抛 `PlatformSettingsError`。

    未提供的分组回落 schema 默认；未知分组/键一律拒绝（fail-closed）。`batch_platform_limit`
    及 chat_*_hard_max_bytes 是环境项上界，由调用方注入（本模块不读环境）。
    """
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise PlatformSettingsError("平台设置必须是对象")
    unknown = sorted(set(payload) - {"compaction", *_GROUPS})
    if unknown:
        raise PlatformSettingsError(f"平台设置含未知分组: {', '.join(unknown)}")

    kwargs: dict[str, Any] = {}
    if "compaction" in payload:
        kwargs["compaction"] = parse_compaction_settings(payload["compaction"])
    for name, cls in _GROUPS.items():
        if name in payload:
            kwargs[name] = cls(**_coerce_section(name, payload[name], cls, PlatformSettingsError))

    settings = PlatformSettings(**kwargs)
    validate_platform_settings(
        settings,
        batch_platform_limit=batch_platform_limit,
        chat_message_hard_max_bytes=chat_message_hard_max_bytes,
        chat_upload_hard_max_bytes=chat_upload_hard_max_bytes,
        model_context_window_min_tokens=model_context_window_min_tokens,
    )
    return settings


def egress_rules_from_settings(settings: EgressSettings) -> tuple[dict[str, Any], ...]:
    """Parse the Console JSON editor value into validated route dictionaries."""
    try:
        value = json.loads(settings.rules_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise PlatformSettingsError("egress.rules_json 必须是 JSON 数组") from exc
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise PlatformSettingsError("egress.rules_json 必须是对象数组")
    from pydantic import ValidationError

    from .egress_routes import PlatformEgressRule

    try:
        rules = [PlatformEgressRule.model_validate(item) for item in value]
    except ValidationError as exc:
        raise PlatformSettingsError("egress.rules_json 包含无效的平台、路径或限制") from exc
    identities = [(rule.target_instance_id, rule.route_id) for rule in rules]
    if len(set(identities)) != len(identities):
        raise PlatformSettingsError("egress.rules_json 不允许重复的平台和接口")
    return tuple(rule.model_dump(mode="json", exclude_none=True) for rule in rules)


def _at_least(path: str, value: float, minimum: float) -> None:
    if value < minimum:
        raise PlatformSettingsError(f"{path} 必须 ≥ {minimum}")


def _validate(settings: CompactionSettings) -> None:
    if (
        isinstance(settings.history_budget_tokens, bool)
        or not isinstance(settings.history_budget_tokens, int)
        or not 1 <= settings.history_budget_tokens <= HISTORY_BUDGET_TOKENS_MAX
    ):
        raise CompactionConfigError(
            f"history_budget_tokens 必须是 [1, {HISTORY_BUDGET_TOKENS_MAX}] 内的整数"
        )

    tool = settings.tool_result
    if tool.persist_threshold_bytes < 0:
        raise CompactionConfigError("tool_result.persist_threshold_bytes 必须 ≥ 0")

    if settings.summary.enabled and not (settings.summary.model_ref or "").strip():
        raise CompactionConfigError("summary.enabled 必须同时给出 model_ref")


def validate_history_budget_tokens(
    history_budget_tokens: int, *, model_context_window_min_tokens: int | None = None
) -> None:
    """校验单个历史预算叶子；部署最小窗口是额外上界，缺失时不校该条。"""
    _validate(CompactionSettings(history_budget_tokens=history_budget_tokens))
    if model_context_window_min_tokens is None:
        return
    if (
        isinstance(model_context_window_min_tokens, bool)
        or not isinstance(model_context_window_min_tokens, int)
        or model_context_window_min_tokens < 1
    ):
        raise CompactionConfigError("model_context_window_min_tokens 必须是正整数")
    if history_budget_tokens > model_context_window_min_tokens - HISTORY_BUDGET_RESERVE_TOKENS:
        raise CompactionConfigError(
            "history_budget_tokens 不得超过 "
            "model_context_window_min_tokens - HISTORY_BUDGET_RESERVE_TOKENS"
        )


def parse_frozen_compaction_settings(payload: Mapping[str, Any]) -> CompactionSettings:
    """严格解析已冻结的 compaction 块：完整叶子集，不补默认、不接受旧键。"""
    if not isinstance(payload, Mapping):
        raise CompactionConfigError("compaction 必须是对象")
    expected = {"history_budget_tokens", "tool_result", "summary"}
    if set(payload) != expected:
        missing = sorted(expected - set(payload))
        unknown = sorted(set(payload) - expected)
        detail = []
        if missing:
            detail.append(f"缺失: {', '.join(missing)}")
        if unknown:
            detail.append(f"未知: {', '.join(unknown)}")
        raise CompactionConfigError("compaction 冻结配置键不完整或含未知键（" + "；".join(detail) + "）")

    summary = payload["summary"]
    tool_result = payload["tool_result"]
    if not isinstance(summary, Mapping) or set(summary) != {"enabled", "model_ref"}:
        raise CompactionConfigError("summary 冻结配置必须恰好包含 enabled、model_ref")
    if not isinstance(tool_result, Mapping) or set(tool_result) != {"persist_threshold_bytes"}:
        raise CompactionConfigError("tool_result 冻结配置必须恰好包含 persist_threshold_bytes")

    settings = parse_compaction_settings(payload)
    _validate(settings)
    return settings


def _validate_summary_model_ref(summary: SummarySettings) -> None:
    """`model_ref` 只作主键引用的形状校验（UUID），不引入平台默认模型。"""
    if not summary.enabled:
        return
    try:
        uuid.UUID((summary.model_ref or "").strip())
    except ValueError as exc:
        raise CompactionConfigError("compaction.summary.model_ref 必须是既有模型定义的主键（UUID）") from exc


def _validate_agent(agent: AgentSettings) -> None:
    _at_least("agent.max_turns", agent.max_turns, 1)
    _at_least("agent.max_tool_calls", agent.max_tool_calls, 0)
    _at_least("agent.deadline_ms", agent.deadline_ms, 1)
    _at_least("agent.max_model_retries", agent.max_model_retries, 0)
    # 上限 10：阈值过大等于没有刹车，用户仍会长时间等待"卡住"的 Run。
    _at_least("agent.max_identical_failures", agent.max_identical_failures, MIN_IDENTICAL_FAILURES)
    if agent.max_identical_failures > MAX_IDENTICAL_FAILURES:
        raise PlatformSettingsError(
            f"agent.max_identical_failures 必须 ≤ {MAX_IDENTICAL_FAILURES}"
        )


def _validate_task(task: TaskSettings, batch_platform_limit: int | None) -> None:
    _at_least("task.default_deadline_hours", task.default_deadline_hours, 1)
    validate_task_execution_timeout(task.execution_timeout_sec)
    _at_least("task.max_attempts", task.max_attempts, 1)
    _at_least("task.batch_max_concurrency", task.batch_max_concurrency, 1)
    if batch_platform_limit is not None and task.batch_max_concurrency > batch_platform_limit:
        raise PlatformSettingsError(
            f"task.batch_max_concurrency 不得超过 batch_platform_limit（{batch_platform_limit}）"
        )
    _at_least("task.misfire_grace_sec", task.misfire_grace_sec, 0)
    _at_least("task.delivery_max_attempts", task.delivery_max_attempts, 1)
    _at_least("task.delivery_backoff_base_sec", task.delivery_backoff_base_sec, 1)


def validate_task_execution_timeout(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlatformSettingsError("task.execution_timeout_sec must be an integer")
    if not TASK_EXECUTION_TIMEOUT_MIN_SEC <= value <= TASK_EXECUTION_TIMEOUT_MAX_SEC:
        raise PlatformSettingsError(
            "task.execution_timeout_sec must be between "
            f"{TASK_EXECUTION_TIMEOUT_MIN_SEC} and {TASK_EXECUTION_TIMEOUT_MAX_SEC}"
        )
    return value


LEARNING_SETTING_BOUNDS: dict[str, tuple[float, float]] = {
    "retrieval_min_score": (0.0, 1.0),
    "retrieval_preference_items": (0, 20),
    "retrieval_preference_bytes": (0, 16384),
    "experience_min_success_runs": (1, 100),
    "experience_trial_runs": (1, 1000),
    "experience_trial_max_regression": (0.0, 1.0),
    "verification_max_attempts": (1, 10),
    "eval_min_improvement": (0.0, 1.0),
    "eval_min_cases": (1, 1000),
    "eval_max_cases": (1, 1000),
    "eval_max_items_per_case": (1, 100),
}

_LEARNING_CATEGORIES = frozenset({"PROCEDURE", "FAILURE_PATTERN", "VERIFICATION"})


def _validate_learning(learning: LearningSettings) -> None:
    defaults = LearningSettings()
    for item in fields(learning):
        value = getattr(learning, item.name)
        expected = type(getattr(defaults, item.name))
        if type(value) is not expected:
            raise PlatformSettingsError(f"learning.{item.name} 必须是 {expected.__name__}")
    for name, (minimum, maximum) in LEARNING_SETTING_BOUNDS.items():
        value = getattr(learning, name)
        if not minimum <= value <= maximum:
            raise PlatformSettingsError(f"learning.{name} 必须落在 [{minimum}, {maximum}]")
    unknown = sorted(set(learning.experience_auto_activate) - _LEARNING_CATEGORIES)
    if unknown:
        raise PlatformSettingsError(f"learning.experience_auto_activate 含未知类别: {', '.join(unknown)}")


def _validate_memory(memory: MemoryPolicySettings) -> None:
    defaults = MemoryPolicySettings()
    for item in fields(memory):
        value = getattr(memory, item.name)
        expected = type(getattr(defaults, item.name))
        if type(value) is not expected:
            raise PlatformSettingsError(f"memory.{item.name} 必须是 {expected.__name__}")
    for name, (minimum, maximum) in MEMORY_SETTING_BOUNDS.items():
        value = getattr(memory, name)
        if not minimum <= value <= maximum:
            raise PlatformSettingsError(f"memory.{name} 必须落在 [{minimum}, {maximum}]")
    if memory.consolidation_lease_sec < memory.consolidation_timeout_sec + 15:
        raise PlatformSettingsError("memory.consolidation_lease_sec 必须 ≥ consolidation_timeout_sec + 15")


def _validate_artifact(artifact: ArtifactSettings) -> None:
    _at_least("artifact.retention_days", artifact.retention_days, 1)
    _at_least("artifact.max_archive_files", artifact.max_archive_files, 1)
    _at_least("artifact.cleanup_batch_size", artifact.cleanup_batch_size, 1)


def _validate_auth(auth: AuthSettings) -> None:
    _at_least("auth.min_password_length", auth.min_password_length, MIN_PASSWORD_LENGTH_FLOOR)
    _at_least("auth.max_failed_attempts", auth.max_failed_attempts, 1)
    _at_least("auth.lock_duration_minutes", auth.lock_duration_minutes, 1)
    _at_least("auth.session_ttl_hours", auth.session_ttl_hours, 1)


def _validate_locale(locale: LocaleSettings) -> None:
    import holidays
    if locale.default_locale not in SUPPORTED_LOCALES:
        raise PlatformSettingsError(
            f"locale.default_locale 只接受 {' / '.join(SUPPORTED_LOCALES)}，"
            f"收到 {locale.default_locale!r}"
        )
    try:
        ZoneInfo(locale.default_timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise PlatformSettingsError(
            f"locale.default_timezone 必须是合法的 IANA 时区，收到 {locale.default_timezone!r}"
        ) from exc
    region = str(locale.workday_calendar or "").strip().upper()
    if len(region) != 2 or region not in holidays.list_supported_countries():
        raise PlatformSettingsError(
            f"locale.workday_calendar 必须是 holidays 支持的国家/地区代码，"
            f"收到 {locale.workday_calendar!r}"
        )


def _validate_im(im: ImSettings) -> None:
    _validate_bounded_settings("im", im)
    if im.inbound_batch_quiet_ms >= im.inbound_batch_max_wait_ms:
        raise PlatformSettingsError(
            "im.inbound_batch_quiet_ms 必须小于 im.inbound_batch_max_wait_ms"
        )
    if max(im.inbound_batch_quiet_ms, im.inbound_batch_multi_quiet_ms) >= im.inbound_batch_media_wait_ms:
        raise PlatformSettingsError("im.inbound_batch_media_wait_ms 必须大于两个静默窗口")


def _validate_mcp(mcp: McpSettings) -> None:
    _at_least("mcp.max_tools_per_server", mcp.max_tools_per_server, 1)


def _validate_bounded_settings(
    name: str,
    settings: CapacitySettings | ImSettings | ModelPoolSettings | ScheduleSettings | WebchatSettings,
) -> None:
    """同时保护解析输入和直接构造的 dataclass；有限范围也拒绝 NaN/Infinity。"""
    for item in fields(settings):
        path = f"{name}.{item.name}"
        value: object = getattr(settings, item.name)
        integer = isinstance(item.default, int)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PlatformSettingsError(f"{path} 必须是{'整数' if integer else '数字'}")
        if integer and not isinstance(value, int):
            raise PlatformSettingsError(f"{path} 必须是整数")
        minimum, maximum = item.metadata["minimum"], item.metadata.get("maximum")
        if not value >= minimum or (maximum is not None and not value <= maximum):
            allowed = f"≥ {minimum}" if maximum is None else f"[{minimum}, {maximum}]"
            raise PlatformSettingsError(f"{path} 必须是 {allowed} 内的有限数")


def _validate_capacity(capacity: CapacitySettings) -> None:
    _validate_bounded_settings("capacity", capacity)
    if capacity.max_open_runs_per_user > capacity.max_open_runs_per_tenant:
        raise PlatformSettingsError(
            "capacity.max_open_runs_per_user 不得超过 capacity.max_open_runs_per_tenant"
        )


def _validate_schedule(schedule: ScheduleSettings) -> None:
    _validate_bounded_settings("schedule", schedule)
    if schedule.max_concurrent_agentic_executions_per_user > schedule.max_agentic_runs_per_day_per_user:
        raise PlatformSettingsError(
            "schedule.max_concurrent_agentic_executions_per_user "
            "不得超过 schedule.max_agentic_runs_per_day_per_user"
        )


def _validate_webchat(
    webchat: WebchatSettings,
    *,
    chat_message_hard_max_bytes: int | None,
    chat_upload_hard_max_bytes: int | None,
) -> None:
    _validate_bounded_settings("webchat", webchat)
    if webchat.reconnect_base_ms > webchat.reconnect_cap_ms:
        raise PlatformSettingsError("webchat.reconnect_base_ms 不得超过 webchat.reconnect_cap_ms")
    for key, budget_key, maximum in (
        ("text_max_bytes", "chat_message_hard_max_bytes", chat_message_hard_max_bytes),
        ("upload_max_bytes", "chat_upload_hard_max_bytes", chat_upload_hard_max_bytes),
    ):
        if maximum is None:
            continue
        if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 1:
            raise PlatformSettingsError(f"{budget_key} 必须是正整数")
        if getattr(webchat, key) > maximum:
            raise PlatformSettingsError(f"webchat.{key} 不得超过 {budget_key}（{maximum}）")


def validate_platform_settings(
    settings: PlatformSettings,
    *,
    batch_platform_limit: int | None = None,
    chat_message_hard_max_bytes: int | None = None,
    chat_upload_hard_max_bytes: int | None = None,
    model_context_window_min_tokens: int | None = None,
) -> None:
    """校验整份设置文档：分组内范围 + 跨字段联动（未知键在 parse 层拒绝）。

    `batch_platform_limit` 是环境项上界（`SharedSettings.batch_platform_limit`），由调用方注入
    ——contracts 不读环境、不反向依赖 app；传 None 表示不校该条。
    """
    _validate(settings.compaction)
    validate_history_budget_tokens(
        settings.compaction.history_budget_tokens,
        model_context_window_min_tokens=model_context_window_min_tokens,
    )
    _validate_summary_model_ref(settings.compaction.summary)
    _validate_agent(settings.agent)
    _validate_task(settings.task, batch_platform_limit)
    _validate_memory(settings.memory)
    _validate_learning(settings.learning)
    _validate_artifact(settings.artifact)
    _validate_auth(settings.auth)
    _validate_locale(settings.locale)
    _validate_im(settings.im)
    _validate_mcp(settings.mcp)
    _validate_capacity(settings.capacity)
    _validate_bounded_settings("model_pool", settings.model_pool)
    _validate_schedule(settings.schedule)
    _validate_webchat(
        settings.webchat,
        chat_message_hard_max_bytes=chat_message_hard_max_bytes,
        chat_upload_hard_max_bytes=chat_upload_hard_max_bytes,
    )
    egress_rules_from_settings(settings.egress)


#: `auth.min_password_length` 的**绝对下界**（schema 不变量，不是策略值）：策略值由平台设置给出，
#: 但任何租户都不得把它压到这条线以下。请求 DTO 只守这条线（形状校验），更严的策略下界由服务层
#: 按平台设置执行——否则设置调到 8–11 时页面写 min=8、DTO 仍按旧值拦，设置就是假的。
MIN_PASSWORD_LENGTH_FLOOR = 8


__all__ = [
    "COMPACTION_POLICY_KEY",
    "RECALL_MAX_LIMIT",
    "HISTORY_BUDGET_TOKENS_MAX",
    "HISTORY_BUDGET_RESERVE_TOKENS",
    "MAX_IDENTICAL_FAILURES",
    "MIN_IDENTICAL_FAILURES",
    "MIN_PASSWORD_LENGTH_FLOOR",
    "AgentSettings",
    "ArtifactSettings",
    "AuthSettings",
    "CapacitySettings",
    "CompactionConfigError",
    "CompactionSettings",
    "ImSettings",
    "LocaleSettings",
    "McpSettings",
    "ModelPoolSettings",
    "MemoryPolicySettings",
    "MEMORY_SETTING_BOUNDS",
    "NullPlatformSettingsClient",
    "PlatformSettings",
    "PlatformSettingsClient",
    "PlatformSettingsError",
    "PlatformSettingsSnapshot",
    "ScheduleSettings",
    "SummarySettings",
    "TaskSettings",
    "ToolResultSettings",
    "WebchatSettings",
    "compaction_payload",
    "default_compaction_settings",
    "default_platform_settings",
    "EgressSettings",
    "egress_rules_from_settings",
    "merge_compaction_payload",
    "parse_compaction_settings",
    "parse_frozen_compaction_settings",
    "parse_platform_settings",
    "validate_history_budget_tokens",
    "validate_platform_settings",
    "validate_task_execution_timeout",
]
