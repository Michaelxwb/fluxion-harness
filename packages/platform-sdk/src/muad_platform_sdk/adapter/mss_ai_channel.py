"""mss-ai-channel 平台适配器：SESSION 模式，open 端点换 ticket，头部/端点全部可配置。

真实网关协议尚未提供，因此只实现「凭证 → open 端点换 ticket → 业务请求注入 ticket 头」的
通用骨架：端点路径、ticket 字段/头名、鉴权头名均为配置项，不硬编码任何真实地址。HTTP 客户端
通过 `transport` 注入（测试用 `httpx.MockTransport`），绝不真实外呼。
"""

from __future__ import annotations

import base64
import json
from typing import Literal
from urllib.parse import urljoin, urlsplit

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


class MSSettings(BaseModel):
    """mss-ai-channel 平台公开配置（不含任何密钥）。"""

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(default="", title="基础地址（可选，缺省取 resolver_config.base_url）")
    session_endpoint: str = Field(default="/api/v1/open/session", min_length=1, title="open/ticket 端点路径")
    auth_scheme: Literal["bearer", "basic"] = Field(
        default="bearer", title="open 端点鉴权方案（声明式，实际按凭证形态选择）"
    )
    auth_header: str = Field(default="Authorization", min_length=1, title="鉴权请求头名")
    ticket_field: str = Field(default="ticket", min_length=1, title="open 响应中的 ticket 字段名")
    ticket_header: str = Field(default="X-MSS-Ticket", min_length=1, title="ticket 请求头名")
    timeout_seconds: int = Field(default=20, ge=1, le=120, title="请求超时秒数")


class MSSCredential(BaseModel):
    """平台私有凭证：token，或 username + password。"""

    model_config = ConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        json_schema_extra={
            "anyOf": [
                {"required": ["token"]},
                {"required": ["username", "password"]},
            ]
        },
    )

    token: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    username: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})
    password: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"x-secret": True})

    @model_validator(mode="after")
    def _require_token_or_password(self) -> MSSCredential:
        if self.token is None and (self.username is None or self.password is None):
            raise ValueError("credential requires token or username+password")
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


def _resolve_url(platform: PlatformConfig, settings: MSSettings, path: str) -> str:
    base = _base_url(platform, settings)
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path or "://" in path:
        raise PlatformAuthError("PLATFORM_TARGET_INVALID")
    return urljoin(base.rstrip("/") + "/", path.lstrip("/"))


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


def _check(response: httpx.Response) -> None:
    if response.status_code in {401, 403}:
        raise PlatformAuthError("PLATFORM_AUTH_REJECTED")
    if not response.is_success:
        raise PlatformAuthError(
            "PLATFORM_HTTP_ERROR",
            retryable=response.status_code >= 500 or response.status_code == 429,
        )


def _json_payload(response: httpx.Response) -> dict[str, object]:
    try:
        payload = response.json()
    except ValueError:
        raise PlatformAuthError("PLATFORM_RESPONSE_INVALID") from None
    if not isinstance(payload, dict):
        raise PlatformAuthError("PLATFORM_RESPONSE_INVALID")
    return payload


class MSSAIChannelAdapter:
    """mss-ai-channel：open 端点换 ticket，业务请求带鉴权头 + ticket 头。"""

    key = "mss-ai-channel"
    name = "mss-ai-channel"
    version = "1"
    session_mode = SessionMode.SESSION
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
        settings = _settings(platform)
        secret = _credential(credential)
        if secret is None:
            raise PlatformAuthError("CREDENTIAL_INVALID")
        url = _resolve_url(platform, settings, settings.session_endpoint)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            **_auth_headers(settings, secret),
        }
        async with self._client(settings) as client:
            response = await client.post(url, headers=headers)
        _check(response)
        ticket = _json_payload(response).get(settings.ticket_field)
        if not isinstance(ticket, str) or not ticket.strip():
            raise PlatformAuthError("PLATFORM_TICKET_MISSING")
        return PlatformSession(access_token=ticket, adapter_state={"ticket": ticket})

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
        path = request.target.path
        if method not in _HTTP_METHODS or not path:
            raise PlatformAuthError("PLATFORM_HTTP_TARGET_REQUIRED")
        url = _resolve_url(platform, settings, path)
        headers = {"Accept": "application/json"}
        secret = _credential(credential)
        if secret is not None:
            headers.update(_auth_headers(settings, secret))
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
