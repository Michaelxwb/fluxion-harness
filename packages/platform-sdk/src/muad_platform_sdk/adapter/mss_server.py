"""mss-server 平台适配器：凭证注入鉴权头，ticket 人工签发后透传，平台不换票。

`session_mode=NONE`：平台不调用 `/api/admin/session/open`，ticket 由人在管理台点击生成、
经技能调用透传。业务接口用 AI 凭据（token 或 username+password），`/api/admin/*` 用凭证里的
管理凭据（admin_username+admin_password / admin_token）。头名、超时均为配置项；HTTP 客户端
通过 `transport` 注入（测试用 `httpx.MockTransport`），绝不真实外呼。
"""

from __future__ import annotations

import base64
import json
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from ..types import (
    PlatformConfig,
    PlatformRequest,
    PlatformSession,
    PreparedRequest,
    SecretValue,
    SessionMode,
)
from .mss_config import PlatformAuthError

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
#: 管理接口只允许只读方法；写操作（绑定/关闭会话等）必须由人在管理台执行。
_ADMIN_READ_METHODS = frozenset({"GET"})


class MSSettings(BaseModel):
    """mss-server 平台公开配置（不含任何密钥）。"""

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(default="", title="基础地址（可选，缺省取 resolver_config.base_url）")
    auth_scheme: Literal["bearer", "basic"] = Field(
        default="bearer", title="鉴权方案（声明式，实际按凭证形态选择）"
    )
    auth_header: str = Field(default="Authorization", min_length=1, title="鉴权请求头名")
    ticket_header: str = Field(default="X-Mss-Session-Ticket", min_length=1, title="ticket 请求头名")
    admin_token_header: str = Field(
        default="X-Mss-Admin-Token", min_length=1, title="管理台 token 请求头名（/api/admin/* 使用）"
    )
    session_endpoint: str = Field(
        default="", title="预留：open 端点路径；当前不换票，配置被忽略"
    )
    ticket_field: str = Field(default="ticket", min_length=1, title="预留：open 响应中的 ticket 字段名")
    timeout_seconds: int = Field(default=20, ge=1, le=120, title="请求超时秒数")
    request_path_allowlist: list[str] = Field(
        default_factory=lambda: ["/api/"], title="允许代理的路径前缀（白名单，其余一律拒绝）"
    )
    admin_path_prefixes: list[str] = Field(
        default_factory=lambda: ["/api/admin/"], title="管理接口路径前缀（仅这些路径使用管理凭据）"
    )

    @model_validator(mode="after")
    def _validate_path_prefixes(self) -> MSSettings:
        for name in ("request_path_allowlist", "admin_path_prefixes"):
            prefixes = getattr(self, name)
            if not prefixes:
                raise ValueError(f"{name} must not be empty")
            for prefix in prefixes:
                if not prefix.startswith("/") or ".." in prefix or "\\" in prefix or "://" in prefix:
                    raise ValueError(f"{name} prefix must be an absolute path without traversal: {prefix}")
        return self


class MSSCredential(BaseModel):
    """平台私有凭证：token，或 username + password。"""

    model_config = ConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        json_schema_extra={
            "anyOf": [
                {"required": ["token"]},
                {"required": ["username", "password"]},
            ],
            # Console 用这份 JSON Schema 做保存校验；管理凭据必须成对，避免半套到运行期才报错。
            "dependentRequired": {
                "admin_username": ["admin_password"],
                "admin_password": ["admin_username"],
            },
        },
    )

    token: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    username: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    password: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    admin_username: SecretStr | None = Field(
        default=None, min_length=1, json_schema_extra={"x-secret": True}
    )
    admin_password: SecretStr | None = Field(
        default=None, min_length=1, json_schema_extra={"x-secret": True}
    )
    admin_token: SecretStr | None = Field(
        default=None, min_length=1, json_schema_extra={"x-secret": True}
    )

    @model_validator(mode="after")
    def _require_token_or_password(self) -> MSSCredential:
        if self.token is None and (self.username is None or self.password is None):
            raise ValueError("credential requires token or username+password")
        if (self.admin_username is None) != (self.admin_password is None):
            raise ValueError("admin credential requires admin_username+admin_password")
        return self


def _settings(platform: PlatformConfig) -> MSSettings:
    if not platform.enabled or platform.resolver_type != "BASE_URL":
        raise PlatformAuthError("PLATFORM_UNAVAILABLE")
    try:
        return MSSettings.model_validate(platform.adapter_config)
    except ValidationError:
        raise PlatformAuthError("PLATFORM_CONFIG_INVALID") from None


def _credential(value: SecretValue | None) -> MSSCredential | None:
    if value is None:
        return None
    try:
        return MSSCredential.model_validate_json(value.value)
    except ValidationError:
        raise PlatformAuthError("CREDENTIAL_INVALID") from None


def _base_url(platform: PlatformConfig, settings: MSSettings) -> str:
    raw = (settings.base_url or str(platform.resolver_config.get("base_url") or "")).strip()
    parts = urlsplit(raw)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise PlatformAuthError("PLATFORM_CONFIG_INVALID")
    return raw


def _normalize_path(path: str) -> str:
    """严格校验并归一化相对路径，保证"判定路径 == 实际发送路径"。

    拒绝一切可被 HTTP 库或服务端重新解释的形式：点段（`.`/`..`）、重复斜杠、
    百分号编码、反斜杠、query/fragment、空白与控制字符。不依赖 urljoin 做
    归一化——它会把点段消解成另一条路径，使白名单/管理判定与实际请求不一致。
    """
    text = (path or "").strip()
    if (
        not text.startswith("/")
        or text.startswith("//")
        or "://" in text
        or "\\" in text
        or "//" in text
        or "?" in text
        or "#" in text
        or "%" in text
        or any(ch.isspace() or ord(ch) < 0x20 for ch in text)
        or any(part in {"..", "."} for part in text.split("/"))
    ):
        raise PlatformAuthError("PLATFORM_TARGET_INVALID", detail={"reason": "path_not_normalized"})
    return text


def _resolve_url(platform: PlatformConfig, settings: MSSettings, path: str) -> str:
    base = _base_url(platform, settings)
    return base.rstrip("/") + path


def _matches_prefix(path: str, prefixes: list[str]) -> bool:
    """前缀匹配大小写不敏感、容忍无尾斜杠，避免 /api/ADMIN 或 /api/admin 漏判。"""
    lowered = path.lower()
    return any(
        lowered == prefix.rstrip("/").lower() or lowered.startswith(prefix.lower())
        for prefix in prefixes
    )


def _path_allowed(settings: MSSettings, path: str) -> bool:
    return _matches_prefix(path, settings.request_path_allowlist)


def _is_admin_path(settings: MSSettings, path: str) -> bool:
    return _matches_prefix(path, settings.admin_path_prefixes)


def _assert_target_allowed(settings: MSSettings, path: str, method: str) -> None:
    """路径白名单 + 管理接口只读：任何不满足的目标在注入凭据前拒绝。

    管理接口的写操作（绑定/关闭会话等）必须由人在管理台完成，技能侧一律拒绝，
    避免管理凭据被用于变更平台状态。
    """
    if not _path_allowed(settings, path):
        raise PlatformAuthError("PLATFORM_ACCESS_DENIED", detail={"reason": "path_not_allowed"})
    if _is_admin_path(settings, path) and method not in _ADMIN_READ_METHODS:
        raise PlatformAuthError("PLATFORM_ACCESS_DENIED", detail={"reason": "admin_api_read_only"})


def _headers_for_path(settings: MSSettings, credential: MSSCredential, path: str) -> dict[str, str]:
    """管理台只读接口用管理凭据，其余走 AI 凭据；管理凭据缺省时回落到 AI 凭据。"""
    if _is_admin_path(settings, path) and (
        credential.admin_token is not None or credential.admin_username is not None
    ):
        return _admin_headers(settings, credential)
    return _auth_headers(settings, credential)


def _admin_headers(settings: MSSettings, credential: MSSCredential) -> dict[str, str]:
    headers: dict[str, str] = {}
    if credential.admin_username is not None and credential.admin_password is not None:
        raw = f"{credential.admin_username.get_secret_value()}:{credential.admin_password.get_secret_value()}"
        headers[settings.auth_header] = f"Basic {base64.b64encode(raw.encode()).decode()}"
    if credential.admin_token is not None:
        headers[settings.admin_token_header] = credential.admin_token.get_secret_value()
    if not headers:
        raise PlatformAuthError("CREDENTIAL_INVALID")
    return headers


def _auth_headers(settings: MSSettings, credential: MSSCredential) -> dict[str, str]:
    """凭证形态决定鉴权头：token → Bearer；账号密码 → Basic。"""
    if credential.token is not None:
        return {settings.auth_header: f"Bearer {credential.token.get_secret_value()}"}
    username, password = credential.username, credential.password
    if username is None or password is None:
        raise PlatformAuthError("CREDENTIAL_INVALID")
    encoded = base64.b64encode(
        f"{username.get_secret_value()}:{password.get_secret_value()}".encode()
    ).decode()
    return {settings.auth_header: f"Basic {encoded}"}


class MSSServerAdapter:
    """mss-server：凭证注入鉴权头，ticket 由人工签发后透传，平台不换票。

    列表类接口（`/api/admin/*`）使用凭证里的 `admin_*` 一组，其余使用 AI 凭据一组；
    `session_mode=NONE` 表示平台不建立会话——`/api/admin/session/open` 由人在管理台点击。
    后续若开启换票，再把 `session_mode` 改回 SESSION 并放开 `authenticate`。
    """

    key = "mss-server"
    name = "mss-server"
    version = "1"
    session_mode = SessionMode.NONE
    platform_config_schema = MSSettings.model_json_schema()
    credential_schema = MSSCredential.model_json_schema()

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self, settings: MSSettings) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=settings.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=self._transport,
        )

    async def authenticate(
        self,
        platform: PlatformConfig,
        credential: SecretValue,
    ) -> PlatformSession:
        # 换票由人在管理台完成，平台不代开 session；显式失败而不是静默跳过。
        raise PlatformAuthError(
            "PLATFORM_UNAVAILABLE", detail={"reason": "session_exchange_disabled"}
        )

    async def validate(self, platform: PlatformConfig, session: PlatformSession) -> bool:
        del session
        try:
            _base_url(platform, _settings(platform))
        except PlatformAuthError:
            return False
        return True

    async def prepare_request(
        self,
        platform: PlatformConfig,
        session: PlatformSession | None,
        request: PlatformRequest,
        credential: SecretValue | None,
    ) -> PreparedRequest:
        settings = _settings(platform)
        method = (request.target.method or "").upper()
        if method not in _HTTP_METHODS or not request.target.path:
            raise PlatformAuthError("PLATFORM_HTTP_TARGET_REQUIRED")
        # 先归一化再判定，之后 URL 与凭据选择都复用同一条路径，杜绝"判定≠实发"。
        path = _normalize_path(request.target.path)
        _assert_target_allowed(settings, path, method)
        url = _resolve_url(platform, settings, path)
        headers = {"Accept": "application/json"}
        secret = _credential(credential)
        if secret is not None:
            headers.update(_headers_for_path(settings, secret, path))
        ticket = session.adapter_state.get("ticket") if session is not None else None
        if isinstance(ticket, str) and ticket:
            headers[settings.ticket_header] = ticket
        if secret is None and not (isinstance(ticket, str) and ticket):
            raise PlatformAuthError("PLATFORM_AUTH_REQUIRED")
        body = None
        if method == "GET":
            if request.payload:
                url = str(httpx.URL(url).copy_merge_params(request.payload))
        elif request.payload:
            headers["Content-Type"] = "application/json"
            body = json.dumps(request.payload, ensure_ascii=False)
        return PreparedRequest(method=method, url=url, headers=headers, body=body)
