"""mss-ai-channel 平台适配器：SESSION 模式 + 可配置 open 端点/鉴权方案。

外部网关协议尚未提供，这里通过 `httpx.MockTransport` 注入假客户端，绝不真实外呼。
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from muad_contracts import CredentialMode
from muad_platform_sdk import (
    MSSAIChannelAdapter,
    PlatformConfig,
    PlatformRequest,
    PlatformSession,
    PlatformTarget,
    SecretValue,
    SessionMode,
)

OPEN_URL = "https://mss-ai.example/api/v1/open/session"


def _platform(**adapter_config: Any) -> PlatformConfig:
    return PlatformConfig(
        key="mss-ai",
        name="MSS AI Channel",
        resolver_type="BASE_URL",
        resolver_config={"base_url": "https://mss-ai.example"},
        adapter_key="mss-ai-channel",
        adapter_config=adapter_config,
        credential_mode=CredentialMode.USER_ONLY,
    )


def _secret(**payload: str) -> SecretValue:
    return SecretValue(value=json.dumps(payload), version="v1")


def _request(path: str = "/v1/query") -> PlatformRequest:
    return PlatformRequest(target=PlatformTarget(method="POST", path=path), payload={"q": 1})


def test_adapter_identity_and_schemas() -> None:
    adapter = MSSAIChannelAdapter()
    assert adapter.key == "mss-ai-channel"
    assert adapter.name == "mss-ai-channel"
    assert adapter.session_mode == SessionMode.SESSION

    credential_props = adapter.credential_schema["properties"]
    assert credential_props["token"]["x-secret"] is True
    assert credential_props["username"]["x-secret"] is True
    assert credential_props["password"]["x-secret"] is True

    config_props = adapter.platform_config_schema["properties"]
    assert "session_endpoint" in config_props
    assert "ticket_header" in config_props
    assert "base_url" in config_props


async def test_prepare_request_token_credential_uses_bearer() -> None:
    prepared = await MSSAIChannelAdapter().prepare_request(
        _platform(), None, _request(), _secret(token="tok-123")
    )
    assert prepared.method == "POST"
    assert prepared.url == "https://mss-ai.example/v1/query"
    assert prepared.headers["Authorization"] == "Bearer tok-123"
    assert prepared.headers["Content-Type"] == "application/json"
    assert json.loads(prepared.body or "{}") == {"q": 1}
    assert "tok-123" not in repr(prepared)


async def test_prepare_request_password_credential_uses_basic() -> None:
    prepared = await MSSAIChannelAdapter().prepare_request(
        _platform(), None, _request(), _secret(username="u", password="p")
    )
    expected = "Basic " + base64.b64encode(b"u:p").decode()
    assert prepared.headers["Authorization"] == expected


async def test_authenticate_exchanges_credential_for_ticket_then_injects_header() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"ticket": "ticket-123"})

    adapter = MSSAIChannelAdapter(transport=httpx.MockTransport(handler))
    platform = _platform(session_endpoint="/api/v1/open/session")
    session = await adapter.authenticate(platform, _secret(token="tok-open"))

    assert seen["url"] == OPEN_URL
    assert seen["authorization"] == "Bearer tok-open"
    assert isinstance(session, PlatformSession)
    assert session.adapter_state["ticket"] == "ticket-123"

    prepared = await adapter.prepare_request(
        platform, session, _request(), _secret(token="tok-open")
    )
    assert prepared.headers["Authorization"] == "Bearer tok-open"
    assert prepared.headers["X-MSS-Ticket"] == "ticket-123"


async def test_authenticate_honours_custom_endpoint_and_ticket_field() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://mss-ai.example/custom/open"
        return httpx.Response(200, json={"session": "sess-9"})

    adapter = MSSAIChannelAdapter(transport=httpx.MockTransport(handler))
    platform = _platform(session_endpoint="/custom/open", ticket_field="session")
    session = await adapter.authenticate(platform, _secret(username="u", password="p"))
    assert session.adapter_state["ticket"] == "sess-9"
    # open 端点同样走账密 Basic 鉴权。
    assert session.access_token == "sess-9"


async def test_authenticate_rejects_missing_ticket() -> None:
    from muad_platform_sdk import PlatformAuthError

    adapter = MSSAIChannelAdapter(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    )
    with pytest.raises(PlatformAuthError):
        await adapter.authenticate(_platform(), _secret(token="tok"))


async def test_validate_rejects_invalid_configuration() -> None:
    adapter = MSSAIChannelAdapter()
    assert await adapter.validate(_platform(), PlatformSession()) is True
    assert await adapter.validate(_platform(auth_scheme="digest"), PlatformSession()) is False
    assert await adapter.validate(_platform(ticket_header=""), PlatformSession()) is False
    assert await adapter.validate(_platform(timeout_seconds=0), PlatformSession()) is False
    assert await adapter.validate(_platform(unknown="x"), PlatformSession()) is False


def test_registry_exposes_mss_ai_channel_as_session_adapter() -> None:
    from muad_console_platform.application.platform_adapter_service import build_default_registry

    registry = build_default_registry()
    adapter = registry.get("mss-ai-channel")
    assert adapter.session_mode == SessionMode.SESSION
    # 既有适配器仍在，行为不变。
    assert registry.get("generic-http").session_mode == SessionMode.NONE
    assert registry.get("mss-session").session_mode == SessionMode.SESSION
