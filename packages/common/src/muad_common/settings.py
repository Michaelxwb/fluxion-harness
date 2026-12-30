from functools import lru_cache
from math import isfinite
from re import fullmatch
from typing import Self

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .model_images import ModelImages
from .tls import parse_max_tls_version


class SharedSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", allow_inf_nan=False, hide_input_in_errors=True,
    )

    env: str = "dev"
    log_dir: str = "./.data/logs"
    log_level: str = "INFO"
    default_tenant_id: str = "default"
    api_messages_file: str = "./config/api-messages.yaml"
    agent_messages_file: str = "./config/agent-messages.yaml"

    database_url: str | None = Field(default=None, repr=False)
    redis_url: str | None = Field(default=None, repr=False)
    internal_service_token: str | None = Field(default=None, repr=False)
    channel_probe_url: str | None = None
    # WeCom SDK 连接地址与 CA：仅用于本地真实协议探针（默认空 = SDK 官方地址 + certifi 校验）
    wecom_ws_url: str | None = None
    wecom_ws_ca_file: str | None = None
    #: 企微媒体下载的 TLS 版本上限（空 = 不限制）。只降协议版本，证书校验不变；
    #: 合法值见 `muad_common.tls`（`TLSv1_2` / `TLSv1_3`）。
    wecom_media_max_tls_version: str | None = None
    #: Gateway 的**通用 webhook 通道**配置（JSON 数组：channel/secret/reply_url）。空 = 无 webhook
    #: 通道。secret 是验签密钥，不是 bot 连接密钥；bot secret 只流向持有长连接的 Connector。
    gateway_webhook_channels: str = Field(default="", repr=False)
    webhook_timestamp_tolerance_sec: int = Field(default=300, ge=1)
    #: Gateway 的**远程 Connector 路由面**：这些通道的入站只做路由（建 Run）、出站经
    #: `im.outbound` 交给持有长连接的 Connector（Gateway 不发 WS/不持 secret）。逗号分隔；
    #: 空 = 本部署没有远程通道（WebChat-only 四单元默认）。
    gateway_routed_channels: str = Field(default="")
    #: 入站 Stream 分片/上限（生产者与消费者必须同一口径；design §3.3.1）。
    inbound_stream_shards: int = Field(default=32, ge=1)
    inbound_stream_maxlen: int = Field(default=5_000, ge=100)
    inbound_stream_lost_after_sec: int = Field(default=60, ge=1)
    #: 投递 facade 等待 Connector 结果的有界窗口（超时回可重试错误，不把占位当成功）。
    delivery_stream_wait_sec: float = Field(default=10.0, gt=0)
    #: 同一会话已有活跃 Run 时，新消息在返回 RUN_BUSY 前等待终态提交的有界预算。
    #: 只覆盖“正文已展示、RUN_COMPLETED 尚未提交”的窗口；不排队、不写历史。
    run_finalization_wait_ms: int = Field(default=1000, ge=0, le=5000)

    artifact_root: str = "./.data/artifacts"
    skill_cache_root: str = "./.data/skill-cache"
    #: 用户 Skill 草稿根目录（生产挂 muad-skill-drafts-rwx，只挂 Console）。
    #: 草稿配额：总大小、单文件大小与文件数上限。具体值以部署配置为准。
    skill_draft_quota_mib: int = Field(default=100, ge=1)
    skill_draft_file_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1)
    skill_draft_file_limit: int = Field(default=2000, ge=1)
    #: Workspace 根目录（生产挂 muad-workspaces-rwx；dev 用本地目录）。
    workspace_root: str = "./.data/workspaces"
    #: workspace 配额：单 workspace / 单用户聚合（MiB）与文件数上限。
    workspace_quota_mib: int = Field(default=500, ge=1)
    workspace_user_quota_mib: int = Field(default=500, ge=1)
    workspace_file_limit: int = Field(default=5000, ge=1)
    #: data 跨 Run 持久、outputs 每次执行独立；清理 TTL 按天。
    workspace_data_ttl_days: int = Field(default=30, ge=1)
    #: Skill/Shell 沙箱执行模式：bwrap（生产默认）/ dev-unsafe（仅 ENV=dev）/ disabled（仅 dev）。
    #: dev-unsafe 直接执行宿主进程，**生产必须保持 bwrap**；非 dev 配 dev-unsafe 会在启动期报错。
    sandbox_mode: str = "bwrap"
    #: bwrap 可执行文件路径；空 = 从 PATH 查找。探测失败/版本过旧一律 fail closed。
    sandbox_bwrap_path: str | None = None
    #: 单次执行的 /tmp tmpfs 上限（字节）。
    sandbox_tmpfs_bytes: int = Field(default=16 * 1024 * 1024, ge=1024 * 1024)
    #: 单次执行的真实 UID 进程上限（RLIMIT_NPROC）；per-UID，不是单沙箱进程树配额。
    sandbox_max_processes: int = Field(default=4096, ge=1)
    #: stdout/stderr 单流上限（字节）；超限终止并返回 SANDBOX_OUTPUT_LIMIT。
    sandbox_output_limit_bytes: int = Field(default=64 * 1024, ge=1024)
    #: SKILL_OUTPUT_DIR 的产物登记边界：文件数、单文件、总大小（MiB）。
    skill_output_max_files: int = Field(default=100, ge=1)
    skill_output_max_file_mib: int = Field(default=16, ge=1)
    skill_output_max_total_mib: int = Field(default=64, ge=1)
    migrations_dir: str = "./migrations/versions"
    #: 外部平台验签因子（JSON 对象，按 platform_key 索引）。**只用环境变量 / Secret 注入**，
    #: 不落库、不回显、不进日志。空 = 未配置任何外部平台，对应通道认证返回 503。
    #: 每个平台的键：public_key / issuer / audience / salt / identity_keys /
    #: identity_field_labels / display_name。
    external_assertion_platforms_json: str = Field(default="", repr=False)
    #: 断言最大会话年龄（秒）：``exp`` 恒为 -1 不可信，用签发自报时间兜底。
    #:
    #: ≤0 关闭该闸——验签侧 ``_check_max_age`` 与到期计算 ``_session_expires_at`` 都按此处理，
    #: 关闭时只保留上游给出的正数 ``exp`` 约束。上游 token 的 ``login_time`` 是登录时刻、
    #: 不随使用滑动（Redis TTL 续期不重签 JWT），所以默认覆盖一个完整工作日；0 只用于显式
    #: 关闭的本地/测试配置。默认值必须与 deploy/k8s/base 和 Helm chart 保持同一事实。
    external_assertion_max_session_age_sec: int = Field(default=86400, ge=0)
    #: 外部断言结果缓存 TTL（秒）；具体值以部署配置为准。
    external_assertion_cache_ttl_sec: int = Field(default=60, ge=1)

    console_platform_url: str = "http://127.0.0.1:8000"
    agent_runtime_url: str = "http://127.0.0.1:8001"
    agent_worker_url: str = "http://127.0.0.1:8002"
    im_gateway_url: str = "http://127.0.0.1:8003"
    # 每机器人状态刷新预算（正文/最终结果不占此额度）：**服务资源预算上限**，留在环境。
    im_progress_updates_per_second: float = Field(default=10.0, ge=1.0)

    #: 单进程执行槽默认值按 profile 上界：4 副本 × 256 ≥ 1000 并发 Run。
    #: 生产清单显式声明同值；本地 `.env` 可下调，但容量结论必须按清单/环境变量。
    runtime_execution_concurrency: int = Field(default=256, ge=1, le=256)
    #: 本地 Sync Skill 常规内联窗口。满槽且有排队提示时，单工具回合可按较短窗口交接。
    local_skill_inline_grace_ms: int = Field(default=2000, ge=0)
    local_skill_pressure_grace_ms: int = Field(default=500, ge=1)
    #: 准入闸门之后的最多排队数（每进程）：超过即显式 RUN_CAPACITY_EXCEEDED/429，
    #: 不把请求无限挂在 asyncio 队列里（B-01「有界队列」）。
    runtime_admission_queue_limit: int = Field(default=256, ge=0, le=10000)
    #: memory consolidation 的租户级待处理上限；到界后不再入队（不阻塞已完成的 Run）。
    memory_consolidation_queue_max: int = Field(default=10000, ge=1)
    worker_execution_concurrency: int = Field(default=8, ge=1, le=64)
    gateway_max_concurrent_handlers: int = Field(default=8, ge=1)
    gateway_max_pending_handlers: int = Field(default=256, ge=1)
    gateway_max_pending_per_route: int = Field(default=8, ge=1)
    gateway_max_pending_commands: int = Field(default=32, ge=1)
    gateway_max_sse_subscribers: int = Field(default=1100, ge=1, le=100000)
    runtime_max_sse_subscribers: int = Field(default=1100, ge=1, le=100000)

    #: 单次执行链路导出（Console 只读诊断导出）的有界预算：诊断字段原样，但整体必须有界。
    execution_export_max_events: int = Field(default=10_000, ge=1)
    execution_export_max_task_events: int = Field(default=10_000, ge=1)
    execution_export_max_task_children: int = Field(default=500, ge=1)
    execution_export_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    execution_export_event_excerpt_before: int = Field(default=5, ge=0)
    execution_export_event_excerpt_after: int = Field(default=5, ge=0)

    # Runtime 和 Worker 使用同组参数，各进程独立建池。
    db_pool_size: int = Field(default=50, ge=1)
    db_max_overflow: int = Field(default=0, ge=0)
    db_pool_timeout_sec: float = Field(default=5.0, gt=0)
    console_db_pool_size: int = Field(default=10, ge=1)
    console_db_max_overflow: int = Field(default=10, ge=0)
    console_db_pool_timeout_sec: float = Field(default=5.0, gt=0)
    redis_max_connections: int = Field(default=50, ge=1)

    # Pools are separate per process. Deployment-wide budgets belong to the capacity profile.
    control_http_max_connections: int = Field(default=32, ge=1)
    control_http_max_keepalive: int = Field(default=16, ge=0)
    stream_http_max_connections: int = Field(default=1100, ge=1)
    stream_http_max_keepalive: int = Field(default=64, ge=0)
    model_http_max_connections: int = Field(default=256, ge=1)
    model_http_max_keepalive: int = Field(default=32, ge=0)
    mcp_http_max_connections: int = Field(default=16, ge=1)
    mcp_http_max_keepalive: int = Field(default=8, ge=0)
    mcp_max_inflight: int = Field(default=8, ge=1)
    # 业务出站池按目标并发定容：单 Pod 的 Gateway 每承载一个用户就要一条到 Runtime 的连接
    # （建会话/提交消息），池小于并发时多出的请求只能排队，池等待超时会让正常突发变成 500。
    egress_http_max_connections: int = Field(default=1024, ge=1)
    egress_http_max_keepalive: int = Field(default=256, ge=0)
    egress_max_inflight: int = Field(default=8, ge=1)
    egress_meter_domain: str = Field(default="fluxion-egress", min_length=1, pattern=r"^[^{}\s]+$")
    egress_meter_epoch: str = Field(default="managed-v1", min_length=1, max_length=128)
    egress_cleanup_sec: float = Field(default=2.0, gt=0)
    egress_renewal_interval_sec: float = Field(default=1.0, gt=0)
    egress_source_refresh_sec: float = Field(default=1.0, gt=0)
    egress_stop_margin_sec: float = Field(default=12.0, gt=0)
    upload_http_max_connections: int = Field(default=8, ge=1)
    upload_http_max_keepalive: int = Field(default=4, ge=0)

    http_connect_timeout_sec: float = Field(default=5.0, gt=0)
    http_pool_timeout_sec: float = Field(default=2.0, gt=0)
    control_http_read_timeout_sec: float = Field(default=10.0, gt=0)
    stream_http_read_timeout_sec: float = Field(default=45.0, gt=0)
    model_http_read_timeout_sec: float = Field(default=60.0, gt=0)
    upload_http_read_timeout_sec: float = Field(default=60.0, gt=0)
    mcp_http_read_timeout_sec: float = Field(default=30.0, gt=0)
    egress_http_read_timeout_sec: float = Field(default=30.0, gt=0)

    run_lease_sec: int = Field(default=60, ge=1)
    run_heartbeat_sec: int = Field(default=20, ge=1)
    run_reaper_interval_sec: int = Field(default=30, ge=1)
    #: 学习调度循环周期（秒）：抽取/候选/回放/TRIAL 的后台节拍；关闭学习的租户自动跳过。
    learning_scheduler_interval_sec: int = Field(default=60, ge=1)
    run_event_heartbeat_sec: int = Field(default=15, ge=1)
    run_event_fallback_poll_sec: float = Field(default=5.0, gt=0)
    model_call_lease_sec: int = Field(default=60, ge=1)
    model_call_heartbeat_sec: int = Field(default=20, ge=1)
    #: 模型控制 SETTLED tombstone 的最小保留期与结算宽限（毫秒）；RETAIN=max(settled+min, deadline+grace)
    model_control_tombstone_min_retention_ms: int = Field(default=300_000, ge=1)
    model_control_settlement_grace_ms: int = Field(default=300_000, ge=0)
    #: 每租户 UNKNOWN 未决占用上限；超过后新预占据为上限保留占用，不自动清零
    model_control_max_unknown: int = Field(default=10_000, ge=1)
    #: 每租户模型控制保留 attempt 数量硬上限候选值（单租户内存安全阀，待实测校准）
    model_control_max_retained_attempts: int = Field(default=500_000, ge=1)
    stream_delta_flush_interval_ms: int = Field(default=300, ge=10, le=500)
    stream_delta_flush_bytes: int = Field(default=8192, ge=1024, le=65536)
    sse_event_max_bytes: int = Field(default=262144, ge=1)
    sse_subscriber_buffer_bytes: int = Field(default=1048576, ge=1)
    sse_total_buffer_bytes: int = Field(default=67108864, ge=1)

    chat_auth_recheck_sec: float = Field(default=15.0, gt=0, le=60)
    chat_exchange_max_body_bytes: int = Field(default=4096, ge=1)
    chat_exchange_per_ip_per_minute: int = Field(default=6000, ge=1)
    chat_message_hard_max_bytes: int = Field(default=1048576, ge=1)
    chat_upload_hard_max_bytes: int = Field(default=52428800, ge=1)

    channel_delivery_concurrency: int = Field(default=4, ge=1)
    channel_delivery_timeout_sec: float = Field(default=12.0, gt=0)
    channel_delivery_lease_sec: float = Field(default=30.0, gt=0)
    channel_delivery_poll_sec: float = Field(default=1.0, gt=0)
    channel_delivery_batch_size: int = Field(default=32, ge=1)
    channel_delivery_retry_base_sec: float = Field(default=1.0, gt=0)
    channel_delivery_retry_cap_sec: float = Field(default=30.0, gt=0)
    channel_delivery_max_attempts: int = Field(default=20, ge=1)

    task_lease_sec: int = Field(default=60, ge=1)
    task_heartbeat_sec: int = Field(default=20, ge=1)
    task_cancel_check_sec: int = Field(default=2, ge=1)
    worker_poll_interval_sec: int = Field(default=5, ge=1)
    #: 部署最小模型窗口（token）；历史预算保存/准入不得超过它减去预留。
    model_context_window_min_tokens: int = Field(default=256000, ge=1)
    batch_platform_limit: int = Field(default=16, ge=1)
    scheduler_poll_interval_sec: int = Field(default=10, ge=1)
    scheduler_batch_size: int = Field(default=100, ge=1)
    #: 同批到期 Schedule 的并行准入上限；领取量不超过批次与该并发上限的较小值。
    scheduler_admission_concurrency: int = Field(default=8, ge=1, le=256)
    #: Fire 准入租约时长；预算覆盖读取/预检/Console 准入/写锁等待，不自动续租。
    scheduler_fire_lease_sec: int = Field(default=120, ge=30, le=3600)
    task_deadline_sweep_interval_sec: int = Field(default=30, ge=1)
    delivery_poll_interval_sec: int = Field(default=5, ge=1)
    delivery_batch_size: int = Field(default=20, ge=1)
    #: 一批完整 UTF-8 JSON 请求的字节上限；单项超限明确失败，整批不截断。
    delivery_batch_max_bytes: int = Field(default=524288, ge=1024)
    # Technical dispatcher settings are frozen at service startup, never model controlled.
    async_tool_dispatch_timeout_sec: float = Field(default=5, gt=0)
    async_tool_dispatch_lease_sec: float = Field(default=30, gt=5)
    async_tool_dispatch_poll_sec: float = Field(default=1, gt=0)
    async_tool_dispatch_batch_size: int = Field(default=32, ge=1, le=1000)
    async_tool_dispatch_retry_base_sec: float = Field(default=1, gt=0)
    async_tool_dispatch_retry_cap_sec: float = Field(default=30, gt=0)
    async_tool_dispatch_max_attempts: int = Field(default=20, ge=1)
    # 入口快照节拍（`BotSnapshotCache` 的拉取间隔）：默认与模块常量 `BOT_SNAPSHOT_POLL_SEC` 同值，
    # 验收栈注入小值，让刚建的 WEBCHAT 入口在可接受等待内进入网关快照（生产行为不变）。
    bot_snapshot_poll_sec: float = Field(default=30.0, gt=0)
    #: Redis 接入模式与集群 seed（design API-01）：默认 standalone；cluster 才走 RedisCluster。
    redis_mode: str = "standalone"
    redis_cluster_seeds: str = ""
    #: Stream 保留窗口（design RET-01）：入站周期 XTRIM MINID；出站 XADD MINID。
    inbound_stream_retention_sec: int = Field(default=600, ge=60)
    outbound_stream_retention_sec: int = Field(default=3_600, ge=300)

    #: 独立后台循环的监督节拍与重启退避（design §4.1）：监督器只观测，不代替循环工作。
    worker_supervision_interval_sec: float = Field(default=5.0, gt=0)
    #: 循环停顿判据 = 该循环自身节拍 × 本倍数；超时即计数并重启。
    worker_loop_stale_factor: int = Field(default=3, ge=1)
    worker_loop_restart_backoff_sec: float = Field(default=1.0, gt=0)
    #: shutdown 取消循环后的有界等待；卡死循环不拖住进程退出。
    worker_loop_shutdown_timeout_sec: float = Field(default=30.0, gt=0)

    model_images: ModelImages = ModelImages.model_validate({})

    @field_validator("*", mode="before")
    @classmethod
    def _strict_resource_numbers(cls, value: object, info: ValidationInfo) -> object:
        if info.field_name is None:
            return value
        kind = cls.model_fields[info.field_name].annotation
        if kind not in (int, float):
            return value
        if isinstance(value, bool):
            raise ValueError("resource budgets must not be booleans")
        if kind is int:
            if isinstance(value, int):
                return value
            if isinstance(value, str) and fullmatch(r"[+-]?[0-9]+", value):
                return int(value)
            raise ValueError("resource budget must be an integer")
        if isinstance(value, (int, float, str)):
            try:
                number = float(value)
            except (ValueError, OverflowError) as exc:
                raise ValueError("resource budget must be a finite number") from exc
            if isfinite(number):
                return number
        raise ValueError("resource budget must be a finite number")

    @field_validator("wecom_media_max_tls_version", mode="before")
    @classmethod
    def _validate_wecom_media_max_tls_version(cls, value: object) -> object:
        """空 = 不设上限；其它值必须是白名单——配置写错在启动期失败，不等第一次握手。"""
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("wecom_media_max_tls_version must be a string")
        parse_max_tls_version(value)
        return value or None

    @model_validator(mode="after")
    def _validate_resource_budgets(self) -> Self:
        self._validate_lease_budgets()
        self._validate_http_budgets()
        self._validate_stream_budgets()
        self._validate_delivery_budgets()
        self._validate_sandbox_budgets()
        return self

    def _validate_sandbox_budgets(self) -> None:
        allowed = {"bwrap", "dev-unsafe", "disabled"}
        if self.sandbox_mode not in allowed:
            raise ValueError(f"sandbox_mode must be one of {sorted(allowed)}")
        if self.env != "dev" and self.sandbox_mode != "bwrap":
            raise ValueError(
                "sandbox_mode=dev-unsafe/disabled is only allowed when ENV=dev; "
                "production must use bwrap"
            )

    def _validate_lease_budgets(self) -> None:
        for prefix in ("run", "task", "model_call"):
            if getattr(self, f"{prefix}_lease_sec") < 3 * getattr(self, f"{prefix}_heartbeat_sec"):
                raise ValueError(f"{prefix}_lease_sec must cover at least 3 * {prefix}_heartbeat_sec")

    def _validate_http_budgets(self) -> None:
        for prefix in ("control", "stream", "model", "mcp", "egress", "upload"):
            maximum: int = getattr(self, f"{prefix}_http_max_connections")
            if getattr(self, f"{prefix}_http_max_keepalive") > maximum:
                raise ValueError(f"{prefix}_http_max_keepalive must not exceed {prefix}_http_max_connections")
        # 模型池必须覆盖单进程执行并发：每个在飞执行至多占一条模型连接。池小于并发时，多出来的
        # 调用只能排队，池等待（`http_pool_timeout_sec`，默认 2s）会把正常并发误判成模型不可用。
        if self.model_http_max_connections < self.runtime_execution_concurrency:
            raise ValueError(
                "model_http_max_connections must cover runtime_execution_concurrency"
            )

    def _validate_stream_budgets(self) -> None:
        if self.stream_http_read_timeout_sec < 3 * self.run_event_heartbeat_sec:
            raise ValueError("stream_http_read_timeout_sec must cover at least 3 * run_event_heartbeat_sec")
        if self.sse_subscriber_buffer_bytes < 2 * self.sse_event_max_bytes:
            raise ValueError("sse_subscriber_buffer_bytes must cover at least 2 * sse_event_max_bytes")
        if self.sse_total_buffer_bytes < self.sse_subscriber_buffer_bytes:
            raise ValueError("sse_total_buffer_bytes must cover sse_subscriber_buffer_bytes")

    def _validate_delivery_budgets(self) -> None:
        for prefix in ("channel_delivery", "async_tool_dispatch"):
            if getattr(self, f"{prefix}_timeout_sec") >= getattr(self, f"{prefix}_lease_sec"):
                raise ValueError(f"{prefix}_timeout_sec must be less than {prefix}_lease_sec")
            if getattr(self, f"{prefix}_retry_base_sec") > getattr(self, f"{prefix}_retry_cap_sec"):
                raise ValueError(f"{prefix}_retry_base_sec must not exceed {prefix}_retry_cap_sec")

    def require_database_url(self) -> str:
        if not self.database_url:
            raise RuntimeError("DATABASE_URL is required but not configured")
        return self.database_url

    def require_redis_url(self) -> str:
        if not self.redis_url:
            raise RuntimeError("REDIS_URL is required but not configured")
        return self.redis_url


@lru_cache(maxsize=1)
def process_settings() -> SharedSettings:
    """本进程唯一的启动设置快照：热路径唯一允许的构造点。

    `SharedSettings()` 每次构造都会重新读环境与 `.env`（实测 1.5–3ms）；在每请求/每事件
    路径上，100 并发即可吃掉约 30% 单核（2026-10-27 100 用户 profile）。生产热路径一律用
    本函数；`.env`/环境变量变更在进程内不自动生效，需重启（测试用 `reset_settings_cache`）。
    调用方只读，不得修改返回对象。
    """
    return SharedSettings()


def reset_settings_cache() -> None:
    """测试/CLI 专用：环境变更后重建进程级设置快照；生产不调用。"""
    process_settings.cache_clear()
