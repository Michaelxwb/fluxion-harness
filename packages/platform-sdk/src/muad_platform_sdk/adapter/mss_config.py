"""Public platform settings and private account material have separate schemas."""

import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, ValidationError, field_validator

from ..types import PlatformConfig, SecretValue

# A final newline must fail validation in both Pydantic and JSON Schema.
_LOGIN_SIGN_PATH_PATTERN = re.compile(r"^/(?!/)[^?#\\\s\x00-\x1f\x7f-\x9f]*(?![\s\S])")


class PlatformAuthError(RuntimeError):
    """平台交互失败：``detail`` 只承载**非正常响应**的可读原因（HTTP 非 2xx / 业务 code≠0）。

    `detail` 形如 ``{"http_status": 401, "business_code": 9348, "message": "签名校验失败"}``，
    由适配器按白名单字段采集、截断并擦除本次凭据值；成功路径不产生该字段。
    """

    def __init__(
        self,
        code: str,
        *,
        retryable: bool = False,
        detail: dict[str, object] | None = None,
        platform_sessions: dict[str, object] | None = None,
    ) -> None:
        self.code = code
        self.retryable = retryable
        self.detail = detail
        #: 预登录/批量获取失败时的逐平台报告；只含安全投影，不进入日志。
        self.platform_sessions = platform_sessions
        super().__init__(code)


class MSSSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth_mode: Literal["hmac", "json"] = Field(default="hmac", title="登录认证方式")
    login_body: dict[str, JsonValue] | None = Field(default=None, title="公共登录请求体")
    login_headers: dict[str, str] = Field(default_factory=dict, title="公共登录请求头")
    business_headers: dict[str, str] = Field(default_factory=dict, title="公共业务请求头")
    login_cookie_name: str = Field(default="soc-token", min_length=1, title="登录 Cookie 名")
    session_endpoint: str = Field(
        default="/gateway/mss-auth-acl-service/v1/certification/login_agent", title="登录接口路径"
    )
    login_sign_path: str = Field(
        default_factory=str, strict=True, pattern=_LOGIN_SIGN_PATH_PATTERN, title="MSSW HMAC 登录签名路径"
    )
    branch_tag: Literal["MSSP-ADAPTER", "MSSW-ADAPTER"] = Field(default="MSSP-ADAPTER", title="登录分支标识")
    csrf_header: Literal["X-CSRFToken", "x-csrf-token"] = Field(
        default="X-CSRFToken", title="业务 CSRF 请求头"
    )
    health_endpoint: str = Field(default="/v1/rtt", title="登录态校验路径")
    csrf_enabled: bool = Field(default=False, title="登录前获取 CSRF")
    csrf_endpoint: str = Field(default="/v1/certification/get_token", title="CSRF 接口路径")
    host_header: str = Field(default="", title="Host 请求头（可选）")
    referer: str = Field(default="", title="Referer 请求头（可选）")
    timezone: str = Field(default="+08:00", title="业务时区")
    session_ttl_seconds: int = Field(default=7200, ge=60, le=86400, title="登录态最长缓存秒数")
    timeout_seconds: int = Field(default=20, ge=1, le=120, title="请求超时秒数")
    ca_bundle: str = Field(default="", title="内部 CA 文件路径（可选）")

    @field_validator("business_headers")
    @classmethod
    def validate_business_headers(cls, value: dict[str, str]) -> dict[str, str]:
        if any(key.lower() in {"authorization", "cookie", "set-cookie", "host"} for key in value):
            raise ValueError("business headers must not contain credentials or Host")
        return value


class AKSKCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ak: SecretStr = Field(min_length=1, title="AK", json_schema_extra={"x-secret": True})
    sk: SecretStr = Field(min_length=1, title="SK", json_schema_extra={"x-secret": True})


def settings(platform: PlatformConfig) -> MSSSettings:
    if not platform.enabled or platform.resolver_type != "BASE_URL":
        raise PlatformAuthError("PLATFORM_UNAVAILABLE")
    try:
        return MSSSettings.model_validate(platform.adapter_config)
    except ValidationError:
        raise PlatformAuthError("PLATFORM_CONFIG_INVALID") from None


class MSSCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    ak: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    sk: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    body: dict[str, JsonValue] | None = Field(default=None, repr=False)


def credentials(value: SecretValue) -> MSSCredential:
    try:
        return MSSCredential.model_validate_json(value.value)
    except ValidationError:
        raise PlatformAuthError("CREDENTIAL_INVALID") from None


def signing_credentials(payload: MSSCredential) -> AKSKCredential:
    try:
        return AKSKCredential.model_validate({"ak": payload.ak, "sk": payload.sk})
    except ValidationError:
        raise PlatformAuthError("CREDENTIAL_INVALID") from None


def platform_url(platform: PlatformConfig, path: str) -> str:
    base = str(platform.resolver_config.get("base_url", ""))
    origin, target = urlsplit(base), urlsplit(path)
    if (
        origin.scheme not in {"http", "https"}
        or not origin.hostname
        or origin.username
        or origin.password
        or origin.query
        or origin.fragment
        or target.scheme
        or target.netloc
        or target.fragment
        or "\\" in path
        or not path.startswith("/")
        or path.startswith("//")
    ):
        raise PlatformAuthError("PLATFORM_TARGET_INVALID")
    return urljoin(base.rstrip("/") + "/", path.lstrip("/"))
