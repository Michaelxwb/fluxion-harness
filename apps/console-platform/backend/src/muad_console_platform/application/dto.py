import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from muad_contracts import ChannelName, CredentialMode
from muad_contracts.canonical import ensure_strict_json
from muad_contracts.platform_settings import MIN_PASSWORD_LENGTH_FLOOR
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

# Agent 系统提示的字节上限。**故意取宽**：目的是接住「误贴了一整份手册」，不是塑造正常用法
# （dev 库可校准的样本只有 2 行、最长 32 字节 ⇒ 这是判断不是测量）。取 UTF-8 字节而非字符数，
# 与仓库里所有提示词侧阈值同口径（目录预算是 8 KiB，两者可以直接比）。
MAX_INSTRUCTIONS_BYTES = 32 * 1024


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class PasswordChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1)
    # 只守 schema **绝对下界**；更严的策略下界由服务层按平台设置执行（`auth.min_password_length`）。
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH_FLOOR, max_length=256)


class AccountCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=128)
    # 同 `PasswordChangeRequest.new_password`：DTO 只守绝对下界，策略下界在服务层。
    password: str = Field(min_length=MIN_PASSWORD_LENGTH_FLOOR, max_length=256)
    role: Literal["ADMIN", "BUILDER"] = "BUILDER"


class ConsoleAccountInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    username: str
    display_name: str
    role: str


def _non_blank_instructions(value: str | None) -> str | None:
    """`instructions` 先 trim 再判空，并卡住字节上限（2026-10-07）。

    `min_length=1` 只挡空串：`"   "` 能通过，而装配侧 `DefaultPromptBuilder.build` 会
    `instructions.strip()` —— 于是**保存时合法、发出去是空系统提示**，模型没有任何行为基线，
    而且不报错（症状只会是「这个 Agent 不太听话」，没有任何日志指向它）。

    这正是 `harness-api` 记过的那条教训的形状：**同一个违规不能按下界分在两个层判定**
    （密码长度那两个下界——拦截点会从 DTO 悄悄挪到服务层，同一个输入从 422 变成 400）。

    上限**只能在保存边界拒，不能在装配时截**：截断系统提示等于换了一个 Agent
    （`harness-arch`：降级必须语义等价，否则不许降级）。取 UTF-8 字节而非字符数，与目录预算
    （agent-core 的 `MAX_CATALOG_BYTES`）同一口径，两者可以直接比。
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError("instructions must not be blank")
    if len(stripped.encode("utf-8")) > MAX_INSTRUCTIONS_BYTES:
        raise ValueError(f"instructions must not exceed {MAX_INSTRUCTIONS_BYTES} UTF-8 bytes")
    return stripped


class AgentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    description: str | None = None
    instructions: str = Field(min_length=1)
    model_id: uuid.UUID
    runtime_config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("runtime_config")
    @classmethod
    def _strict_runtime_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        ensure_strict_json(value)
        return value

    @field_validator("instructions")
    @classmethod
    def _instructions_not_blank(cls, value: str) -> str:
        return _non_blank_instructions(value)  # type: ignore[return-value]


class AgentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    instructions: str | None = Field(default=None, min_length=1)
    model_id: uuid.UUID | None = None
    runtime_config: dict[str, Any] | None = None
    enabled: bool | None = None
    expected_revision: int = Field(ge=1)

    @field_validator("name", "instructions", "model_id", "runtime_config", "enabled", mode="before")
    @classmethod
    def _required_fields_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("field must not be null")
        return value

    @field_validator("runtime_config")
    @classmethod
    def _strict_runtime_config(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        ensure_strict_json(value)
        return value

    @field_validator("instructions")
    @classmethod
    def _instructions_not_blank(cls, value: str | None) -> str | None:
        return _non_blank_instructions(value)


class AgentListItem(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    key: str
    name: str
    description: str | None
    model_id: uuid.UUID
    model_name: str = ""
    enabled: bool
    revision: int
    skill_count: int = 0
    mcp_count: int = 0
    channel_count: int = 0
    user_count: int = 0
    update_time: datetime


class AgentDetail(AgentListItem):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    instructions: str
    runtime_config: dict[str, Any]
    create_time: datetime


class SkillUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    platform_label: str | None = Field(default=None, max_length=128)
    enabled: bool | None = None
    #: 校验在 SkillService 内完成（非法值统一返回 400 COMMON_BAD_REQUEST）。
    risk_level: str | None = None


class SkillUserScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_scope: Literal["ALL", "SELECTED"]


class SkillReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: uuid.UUID
    action: Literal["APPROVE", "REJECT"]
    review_note: str | None = Field(default=None, max_length=2000)


class SkillArtifactDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    artifact_id: uuid.UUID
    skill_id: uuid.UUID
    version: str
    checksum: str
    storage_key: str
    execution_mode: str
    default_script: str | None
    package_size: int
    validation_status: str
    validation_message: str | None = None
    instructions: str = ""
    frontmatter: dict[str, Any]
    platforms: list[str] = Field(default_factory=list)
    manifest: dict[str, Any]
    created_by: uuid.UUID
    create_time: datetime
    review_status: str
    review_note: str | None = None
    reviewed_by: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    submitted_by_user_id: uuid.UUID | None = None
    submitted_agent_id: uuid.UUID | None = None
    submitted_channel: str | None = None
    source: str


class SkillListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    key: str
    name: str
    description: str
    platform_label: str | None
    platforms: list[str] = Field(default_factory=list)
    source: str
    author: str | None = None
    owner_user_id: uuid.UUID | None = None
    review_status: str | None = None
    user_scope: str
    enabled: bool
    risk_level: Literal["high", "normal"]
    current_artifact_id: uuid.UUID | None
    current_version: str | None
    execution_mode: str | None
    agent_count: int = 0
    user_count: int = 0
    update_time: datetime


class SkillDetail(SkillListItem):
    model_config = ConfigDict(extra="forbid")

    create_time: datetime
    current_artifact: SkillArtifactDetail | None
    agent_count: int
    user_count: int


class SkillUserGrantItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    user_code: str
    display_name: str
    granted_by: uuid.UUID
    create_time: datetime


class SkillAgentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    key: str
    name: str
    enabled: bool
    sort_order: int
    create_time: datetime


class AgentSkillBindingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_id: uuid.UUID
    key: str
    name: str
    description: str
    platform_label: str | None
    user_scope: str
    enabled: bool
    current_artifact_version: str | None
    execution_mode: str | None
    sort_order: int
    create_time: datetime


class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_code: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=128)
    status: str = Field(default="ACTIVE", pattern="^(ACTIVE|DISABLED)$")
    metadata: dict[str, Any] = Field(default_factory=dict)


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    status: str | None = Field(default=None, pattern="^(ACTIVE|DISABLED)$")
    metadata: dict[str, Any] | None = None


class UserBasic(BaseModel):
    """API-02/API-04 响应：用户对象本身，不含聚合计数。"""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    user_code: str
    display_name: str
    status: str
    metadata: dict[str, Any]
    create_time: datetime
    update_time: datetime


class UserListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    user_code: str
    display_name: str
    status: str
    agent_grant_count: int
    credential_count: int
    identity_count: int
    memory_count: int
    experience_count: int
    create_time: datetime
    update_time: datetime


class UserDetail(UserBasic):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    agent_grant_count: int
    credential_count: int
    identity_count: int
    memory_count: int
    experience_count: int


class AgentGrantItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    agent_key: str
    agent_name: str
    enabled: bool
    granted_at: datetime
    granted_by: uuid.UUID


CONSOLE_TIME_PATTERN = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$"
#: Console 面向接口的时间出参（与 `format_console_time` 同一口径；必须带 offset）。
ConsoleTime = Annotated[str, Field(pattern=CONSOLE_TIME_PATTERN)]


class BindCodeCreateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bind_code: str
    expires_at: datetime
    status: str


class IdentityItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    channel: str
    external_user_id: str
    bot_id: str
    bound_at: datetime
    last_active_at: datetime | None
    user_status: str


def require_sent_output_budget(params: dict[str, Any]) -> dict[str, Any]:
    """`params.max_tokens` 必须是正整数 —— 它是 OPENAI 调用**真正发送**的输出预算键。

    Runtime 侧把该键直传供方（`executor` → OPENAI provider 的请求体）；同义但从不发送的
    键（如 `max_output_tokens`）不能冒充输出预算：容量预占按实际发送上限算，写错键会让
    预占与真实消耗脱节。缺失、布尔、浮点、字符串、非正数一律拒绝。
    """
    budget = params.get("max_tokens")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise ValueError(
            "params.max_tokens must be a positive integer: it is the output budget actually sent"
        )
    return params


class ModelCreateRequest(BaseModel):
    """逻辑模型创建：只声明协议/型号/供方与参数，**不携带**连接与密钥。

    执行入口（base_url/api_key）的唯一权威是物理凭据 `model_credential`，由成员关系
    （`model_deployment`）挂载；逻辑模型既不接收也不回显这两类字段。
    """

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    protocol: Literal["OPENAI"] = "OPENAI"
    model_id: str = Field(min_length=1, max_length=128)
    #: 供方标识，原样保存（`''` = 尚未声明，待成员绑定前显式声明；不静默归一大小写）
    provider_key: str = Field(default="", max_length=128)
    params: dict[str, Any]
    enabled: bool = True

    @field_validator("params")
    @classmethod
    def _require_output_budget(cls, value: dict[str, Any]) -> dict[str, Any]:
        return require_sent_output_budget(value)


class ModelUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    model_id: str | None = Field(default=None, min_length=1, max_length=128)
    provider_key: str | None = Field(default=None, max_length=128)
    params: dict[str, Any] | None = None
    enabled: bool | None = None

    @field_validator("params")
    @classmethod
    def _require_output_budget(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if value is None else require_sent_output_budget(value)


class ModelListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    key: str
    name: str
    protocol: str
    model_id: str
    provider_key: str
    params: dict[str, Any]
    revision: int
    enabled: bool
    last_test_status: str
    last_test_at: datetime | None
    create_time: datetime
    update_time: datetime


class ModelBatchTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)


class ModelProbeTarget(BaseModel):
    """物理 Key 检测的一组显式成员目标：只探测被点名的 (model_id, credential_id)。"""

    model_config = ConfigDict(extra="forbid")

    model_id: uuid.UUID
    credential_id: uuid.UUID


class ModelCredentialProbeRequest(BaseModel):
    """物理 Key 检测请求（API-16 的检测面）：至多 50 组，不自动遍历模型×Key。"""

    model_config = ConfigDict(extra="forbid")

    targets: list[ModelProbeTarget] = Field(min_length=1, max_length=50)


class PlatformCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    resolver_type: Literal["BASE_URL", "SERVICE_DISCOVERY"]
    resolver_config: dict[str, Any]
    adapter_key: str = Field(min_length=1, max_length=128)
    adapter_config: dict[str, Any] = Field(default_factory=dict)
    credential_mode: CredentialMode
    enabled: bool = True


class PlatformUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    resolver_type: Literal["BASE_URL", "SERVICE_DISCOVERY"] | None = None
    resolver_config: dict[str, Any] | None = None
    adapter_key: str | None = Field(default=None, min_length=1, max_length=128)
    adapter_config: dict[str, Any] | None = None
    credential_mode: CredentialMode | None = None
    enabled: bool | None = None


MAX_MCP_AUTH_HEADER_COUNT = 32
MAX_MCP_AUTH_HEADER_VALUE_BYTES = 4 * 1024
MAX_MCP_AUTH_HEADER_TOTAL_BYTES = 16 * 1024
MAX_MCP_AUTH_SECRET_LENGTH = 4096

_RESERVED_AUTH_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "accept",
        "content-type",
        "mcp-session-id",
        "mcp-protocol-version",
        "authorization",
        "cookie",
    }
)
_SENSITIVE_AUTH_HEADER_MARKERS = (
    "token",
    "secret",
    "password",
    "credential",
    "api-key",
    "apikey",
    "private-key",
)
_HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_FORBIDDEN_HEADER_VALUE_CHARS = ("\r", "\n", "\x00")


def _validate_header_name(name: str) -> None:
    if not _HEADER_NAME_PATTERN.fullmatch(name):
        raise ValueError("header name must be an RFC 7230 token")
    lowered = name.lower()
    if lowered in _RESERVED_AUTH_HEADERS:
        raise ValueError("reserved header name")
    if any(marker in lowered for marker in _SENSITIVE_AUTH_HEADER_MARKERS):
        raise ValueError("sensitive header name")


def _validate_secret_header_name(name: str) -> None:
    if not _HEADER_NAME_PATTERN.fullmatch(name):
        raise ValueError("secret header name must be an RFC 7230 token")
    if name.lower() in _RESERVED_AUTH_HEADERS:
        raise ValueError("reserved secret header name")
    if len(name.encode("utf-8")) > MAX_MCP_AUTH_HEADER_VALUE_BYTES:
        raise ValueError("secret header name is too long")


def _validate_header_value(value: str) -> None:
    if any(char in value for char in _FORBIDDEN_HEADER_VALUE_CHARS):
        raise ValueError("header value contains a forbidden control character")
    if len(value.encode("utf-8")) > MAX_MCP_AUTH_HEADER_VALUE_BYTES:
        raise ValueError("header value is too long")


class McpAuthConfig(BaseModel):
    """MCP 服务级非密认证配置：静态请求头 + 承载 auth_secret 的请求头名。"""

    model_config = ConfigDict(extra="forbid")

    headers: dict[str, str] = Field(default_factory=dict)
    secret_header: str | None = None

    @field_validator("secret_header")
    @classmethod
    def _normalize_secret_header(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        _validate_secret_header_name(value)
        return value

    @model_validator(mode="after")
    def _validate_config(self) -> Self:
        if len(self.headers) > MAX_MCP_AUTH_HEADER_COUNT:
            raise ValueError("too many static headers")
        seen: set[str] = set()
        total_bytes = 0
        for name, value in self.headers.items():
            _validate_header_name(name)
            _validate_header_value(value)
            lowered = name.lower()
            if lowered in seen:
                raise ValueError("duplicate static header")
            seen.add(lowered)
            total_bytes += len(name.encode("utf-8")) + len(value.encode("utf-8"))
        if self.secret_header is not None:
            if self.secret_header.lower() in seen:
                raise ValueError("secret header conflicts with a static header")
            total_bytes += len(self.secret_header.encode("utf-8"))
        if total_bytes > MAX_MCP_AUTH_HEADER_TOTAL_BYTES:
            raise ValueError("static headers exceed the total size limit")
        return self


#: 能力角色白名单（design §3.3.1）；本期仅 COMMAND_ADJUDICATOR。
CAPABILITY_ROLES = ("COMMAND_ADJUDICATOR",)
_CAPABILITY_SOURCES = {"command", "command_id", "target"}
_FIELD_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


class McpCapabilityDTO(BaseModel):
    """一条能力声明（不含密钥）。路径只允许简单字段名或一层点路径。"""

    model_config = ConfigDict(extra="forbid")

    role: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=128)
    request_map: dict[str, str] = Field(default_factory=dict)
    verdict_paths: dict[str, str]

    @field_validator("role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        if value not in CAPABILITY_ROLES:
            raise ValueError(f"unknown capability role: {value!r}")
        return value

    @field_validator("request_map")
    @classmethod
    def _validate_request_map(cls, value: dict[str, str]) -> dict[str, str]:
        for key, source in value.items():
            if not _FIELD_IDENT.match(key):
                raise ValueError(f"invalid request_map field: {key!r}")
            if source not in _CAPABILITY_SOURCES:
                raise ValueError(f"invalid request_map source: {source!r}")
        return value

    @field_validator("verdict_paths")
    @classmethod
    def _validate_verdict_paths(cls, value: dict[str, str]) -> dict[str, str]:
        decision = value.get("decision")
        if not isinstance(decision, str) or not _is_dotted_path(decision):
            raise ValueError("verdict_paths.decision required and must be a dot-path")
        reason = value.get("reason")
        if reason is not None and not _is_dotted_path(reason):
            raise ValueError("verdict_paths.reason must be a dot-path")
        return value


def _is_dotted_path(value: str) -> bool:
    parts = value.split(".")
    return 1 <= len(parts) <= 2 and all(_FIELD_IDENT.match(part) for part in parts)


def validate_capabilities(
    capabilities: list[McpCapabilityDTO],
    *,
    catalog_tool_names: set[str] | None,
    other_adjudicator_exists: bool,
) -> None:
    """后端权威校验：role 合法（DTO 层）、tool 在 catalog、同租户 COMMAND_ADJUDICATOR 唯一。

    ``catalog_tool_names=None`` 表示创建期还没有发现工具目录，跳过 tool 校验（role/唯一性照常）。
    """
    if catalog_tool_names is not None:
        for capability in capabilities:
            if capability.tool not in catalog_tool_names:
                raise ValueError(f"capability tool not in catalog: {capability.tool!r}")
    adjudicators = [c for c in capabilities if c.role == "COMMAND_ADJUDICATOR"]
    if other_adjudicator_exists and adjudicators:
        raise ValueError("tenant already has a COMMAND_ADJUDICATOR MCP")
    if len(adjudicators) > 1:
        raise ValueError("at most one COMMAND_ADJUDICATOR capability per server")


class McpServerListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mcp_id: uuid.UUID
    key: str
    name: str
    transport: str
    endpoint: str
    user_scope: str
    enabled: bool
    connection_status: str
    tool_count: int = 0
    using_agent_count: int = 0
    selected_user_count: int = 0
    last_discovered_at: datetime | None = None
    update_time: datetime


class McpServerDetail(McpServerListItem):
    model_config = ConfigDict(extra="forbid")

    tool_catalog_revision: int = 0
    tool_catalog_hash: str | None = None
    last_discovery_error: str | None = None
    connect_timeout_ms: int
    tool_cache_ttl_sec: int
    auth_config: McpAuthConfig
    auth_secret_configured: bool = False
    capabilities: list[McpCapabilityDTO] = Field(default_factory=list)


class McpCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    key: str = Field(min_length=1, max_length=128)
    endpoint: str = Field(min_length=1)
    transport: str | None = None
    user_scope: Literal["ALL", "SELECTED"] | None = None
    enabled: bool | None = None
    auth_secret: str | None = Field(default=None, max_length=MAX_MCP_AUTH_SECRET_LENGTH)
    auth_config: dict[str, Any] | None = None
    connect_timeout_ms: int | None = Field(default=None, ge=100, le=60000)
    tool_cache_ttl_sec: int | None = Field(default=None, ge=1, le=86400)
    capabilities: list[McpCapabilityDTO] | None = None


class McpUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    endpoint: str | None = None
    transport: str | None = None
    enabled: bool | None = None
    auth_secret: str | None = Field(default=None, max_length=MAX_MCP_AUTH_SECRET_LENGTH)
    auth_config: dict[str, Any] | None = None
    connect_timeout_ms: int | None = Field(default=None, ge=100, le=60000)
    tool_cache_ttl_sec: int | None = Field(default=None, ge=1, le=86400)
    capabilities: list[McpCapabilityDTO] | None = None


class McpUserGrantItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    user_code: str
    display_name: str
    granted_by: uuid.UUID
    create_time: datetime


class McpAgentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    key: str
    name: str
    enabled: bool
    create_time: datetime


class McpUserScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_scope: Literal["ALL", "SELECTED"]


class McpTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_ms: int | None = Field(default=None, ge=100, le=60000)


class AgentBindSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sort_order: int = Field(default=0, ge=0, le=9999)


class ChannelCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 通道名是开放 string（新增通道只加适配器）；DB 列是 `String(32)`，这里按同一上限校验。
    channel: ChannelName = Field(default="WECOM", min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    bot_id: str = Field(min_length=1, max_length=256)
    #: 企微入口必填；WEBCHAT 稳定入口不携带企微凭据（按通道裁决在服务层）。
    secret: str | None = Field(default=None, min_length=1)
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)


class ChannelUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    bot_id: str | None = Field(default=None, min_length=1, max_length=256)
    secret: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None
    config: dict[str, Any] | None = None


class AuditExportCreateRequest(BaseModel):
    """API-05 请求体：`export_format` 必填 + 与 API-01 一致的筛选条件（均可选）。"""

    model_config = ConfigDict(extra="forbid")

    export_format: str = Field(max_length=8)
    keyword: str | None = Field(default=None, max_length=128)
    audit_type: str | None = Field(default=None, max_length=32)
    resource_type: str | None = Field(default=None, max_length=64)
    resource_id: uuid.UUID | None = None
    actor_user_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    action: str | None = Field(default=None, max_length=64)
    result_status: str | None = Field(default=None, max_length=64)
    trace_id: str | None = Field(default=None, max_length=64)
    start_time: datetime | None = None
    end_time: datetime | None = None


# ---------------------------------------------------------------------------
# 外部平台身份（API-17 ~ API-24）：管理员手工登记，身份与入口授权分两表。
# ---------------------------------------------------------------------------


class ExternalPlatformItem(BaseModel):
    """API-17：平台元数据投影。**不含任何验签因子**。"""

    model_config = ConfigDict(extra="forbid")

    platform_key: str
    display_name: str
    configured: bool
    identity_keys: list[str]
    identity_field_labels: dict[str, str] = Field(default_factory=dict)
    #: 该平台归属的外部断言通道名（驱动 Console 建入口时的通道下拉与「无 secret」判定）。
    channel: str = ""


class ExternalEntryItem(BaseModel):
    """API-19：可绑定的入口（一行 bot_account）。"""

    model_config = ConfigDict(extra="forbid")

    entry_id: uuid.UUID
    bot_id: str
    name: str
    channel: str
    agent_id: uuid.UUID
    agent_name: str
    granted: bool


class ExternalEntryGrantItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: uuid.UUID
    bot_id: str
    name: str


class ExternalIdentityItem(BaseModel):
    """API-24：用户级外部身份 + 其入口授权。"""

    model_config = ConfigDict(extra="forbid")

    identity_id: uuid.UUID
    platform_key: str
    identity: dict[str, str]
    status: str
    grants: list[ExternalEntryGrantItem] = Field(default_factory=list)


class ExternalIdentityUpsertRequest(BaseModel):
    """API-18：字段集合必须与平台 `identity_keys` 完全一致。"""

    model_config = ConfigDict(extra="forbid")

    platform_key: str = Field(min_length=1, max_length=64)
    identity: dict[str, str]


class ExternalIdentityUpdateRequest(BaseModel):
    """API-21：编辑身份，只允许改提升值，不允许换 `platform_key`。"""

    model_config = ConfigDict(extra="forbid")

    identity: dict[str, str]


class ExternalGrantCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_account_id: uuid.UUID
