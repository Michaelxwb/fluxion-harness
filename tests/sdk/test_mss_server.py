"""mss-server 平台适配器：凭证注入鉴权头，ticket 人工签发后透传，平台不换票。

外部网关协议尚未提供，这里通过 `httpx.MockTransport` 注入假客户端，绝不真实外呼。
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import jsonschema
import pytest
from muad_contracts import CredentialMode
from muad_platform_sdk import (
    MSSServerAdapter,
    PlatformAuthError,
    PlatformConfig,
    PlatformRequest,
    PlatformSession,
    PlatformTarget,
    SecretValue,
    SessionMode,
)


def _platform(**adapter_config: Any) -> PlatformConfig:
    return PlatformConfig(
        key="mss-server",
        name="mss-server",
        resolver_type="BASE_URL",
        resolver_config={"base_url": "https://mss.example"},
        adapter_key="mss-server",
        adapter_config=adapter_config,
        credential_mode=CredentialMode.USER_ONLY,
    )


def _secret(**payload: str) -> SecretValue:
    return SecretValue(value=json.dumps(payload), version="v1")


def _request(path: str = "/api/v1/ai/exec", method: str = "POST") -> PlatformRequest:
    return PlatformRequest(target=PlatformTarget(method=method, path=path), payload={"q": 1})


def test_adapter_identity_and_schemas() -> None:
    adapter = MSSServerAdapter()
    assert adapter.key == "mss-server"
    assert adapter.name == "mss-server"
    # 平台不换票：不建立会话。
    assert adapter.session_mode == SessionMode.NONE

    credential_props = adapter.credential_schema["properties"]
    for field in ("token", "username", "password", "admin_username", "admin_password", "admin_token"):
        assert credential_props[field]["x-secret"] is True
    # 管理凭据是可选的：AI 凭据仍是必填形态。
    assert "token" not in adapter.credential_schema.get("required", [])

    config_props = adapter.platform_config_schema["properties"]
    assert "ticket_header" in config_props
    assert "admin_token_header" in config_props
    assert "base_url" in config_props


async def test_prepare_request_token_credential_uses_bearer() -> None:
    prepared = await MSSServerAdapter().prepare_request(
        _platform(), None, _request(), _secret(token="tok-123")
    )
    assert prepared.method == "POST"
    assert prepared.url == "https://mss.example/api/v1/ai/exec"
    assert prepared.headers["Authorization"] == "Bearer tok-123"
    assert prepared.headers["Content-Type"] == "application/json"
    assert json.loads(prepared.body or "{}") == {"q": 1}
    # 没有会话就没有 ticket 头；ticket 由人工透传。
    assert prepared.headers.get("X-Mss-Session-Ticket") is None
    assert "tok-123" not in repr(prepared)


async def test_prepare_request_password_credential_uses_basic() -> None:
    prepared = await MSSServerAdapter().prepare_request(
        _platform(), None, _request(), _secret(username="u", password="p")
    )
    expected = "Basic " + base64.b64encode(b"u:p").decode()
    assert prepared.headers["Authorization"] == expected


async def test_admin_path_uses_admin_credential_and_token_header() -> None:
    prepared = await MSSServerAdapter().prepare_request(
        _platform(),
        None,
        _request("/api/admin/state", method="GET"),
        _secret(
            username="ai-user",
            password="ai-pass",
            admin_username="admin",
            admin_password="admin-pass",
            admin_token="adm-token",
        ),
    )
    expected = "Basic " + base64.b64encode(b"admin:admin-pass").decode()
    assert prepared.headers["Authorization"] == expected
    assert prepared.headers["X-Mss-Admin-Token"] == "adm-token"


async def test_admin_path_without_admin_credential_falls_back_to_ai_credential() -> None:
    prepared = await MSSServerAdapter().prepare_request(
        _platform(), None, _request("/api/admin/state", method="GET"), _secret(token="tok-123")
    )
    assert prepared.headers["Authorization"] == "Bearer tok-123"
    assert "X-Mss-Admin-Token" not in prepared.headers


async def test_admin_mutation_is_rejected_even_with_admin_credential() -> None:
    """管理接口写操作（绑定/关闭会话）必须由人完成：注入凭据前就拒绝。"""
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(PlatformAuthError) as raised:
            await MSSServerAdapter().prepare_request(
                _platform(),
                None,
                _request("/api/admin/session/open", method=method),
                _secret(
                    admin_username="admin", admin_password="admin-pass", admin_token="adm-token"
                ),
            )
        assert raised.value.code == "PLATFORM_ACCESS_DENIED"
        assert raised.value.detail.get("reason") == "admin_api_read_only"


async def test_admin_mutation_is_rejected_without_any_credential() -> None:
    """没有凭据也不能把写请求打到管理路径：拒绝与凭据是否存在无关。"""
    with pytest.raises(PlatformAuthError) as raised:
        await MSSServerAdapter().prepare_request(
            _platform(), None, _request("/api/admin/session/open", method="POST"), None
        )
    assert raised.value.code == "PLATFORM_ACCESS_DENIED"
    assert raised.value.detail.get("reason") == "admin_api_read_only"


async def test_path_normalization_bypasses_are_rejected() -> None:
    """urljoin/服务端会消解点段、重复斜杠、编码，判定与实发路径必须一致。"""
    for path in (
        "/api/./admin/session/open",
        "/api/x/../admin/session/open",
        "/api/../internal/health",
        "/api//admin/session/open",
        "/api/%2e%2e/internal/health",
        "/api/admin/session/open?x=1",
        "/api/admin/session/open#frag",
    ):
        with pytest.raises(PlatformAuthError) as raised:
            await MSSServerAdapter().prepare_request(
                _platform(), None, _request(path, method="GET"), _secret(token="tok-123")
            )
        assert raised.value.code == "PLATFORM_TARGET_INVALID", path


async def test_admin_prefix_match_ignores_case_and_trailing_slash() -> None:
    adapter = MSSServerAdapter()
    admin = _secret(
        username="ai-user",
        password="ai-pass",
        admin_username="admin",
        admin_password="admin-pass",
        admin_token="adm-token",
    )
    for path in ("/api/ADMIN/session/open", "/api/Admin/session/open", "/api/admin"):
        with pytest.raises(PlatformAuthError) as raised:
            await adapter.prepare_request(_platform(), None, _request(path, method="POST"), admin)
        assert raised.value.detail.get("reason") == "admin_api_read_only", path
    prepared = await adapter.prepare_request(
        _platform(), None, _request("/api/admin", method="GET"), admin
    )
    assert prepared.headers["X-Mss-Admin-Token"] == "adm-token"


async def test_prepared_url_matches_validated_path() -> None:
    """URL 直接由已校验路径拼接，避免任何库层面的路径归一化。"""
    prepared = await MSSServerAdapter().prepare_request(
        _platform(), None, _request("/api/v1/ai/exec"), _secret(token="tok-123")
    )
    assert prepared.url == "https://mss.example/api/v1/ai/exec"


async def test_path_outside_allowlist_is_rejected() -> None:
    with pytest.raises(PlatformAuthError) as raised:
        await MSSServerAdapter().prepare_request(
            _platform(), None, _request("/internal/health"), _secret(token="tok-123")
        )
    assert raised.value.code == "PLATFORM_ACCESS_DENIED"
    assert raised.value.detail.get("reason") == "path_not_allowed"


async def test_validate_rejects_unsafe_path_prefixes() -> None:
    adapter = MSSServerAdapter()
    for bad in (["api/"], ["/api/../"], ["/api\\"], ["https://evil/"], []):
        assert await adapter.validate(
            _platform(request_path_allowlist=bad), PlatformSession()
        ) is False


async def test_authenticate_is_disabled_because_human_opens_session() -> None:
    adapter = MSSServerAdapter(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ticket": "t"}))
    )
    with pytest.raises(PlatformAuthError) as raised:
        await adapter.authenticate(_platform(), _secret(token="tok"))
    assert raised.value.code == "PLATFORM_UNAVAILABLE"
    assert raised.value.detail.get("reason") == "session_exchange_disabled"


async def test_validate_rejects_invalid_configuration() -> None:
    adapter = MSSServerAdapter()
    assert await adapter.validate(_platform(), PlatformSession()) is True
    assert await adapter.validate(_platform(auth_scheme="digest"), PlatformSession()) is False
    assert await adapter.validate(_platform(ticket_header=""), PlatformSession()) is False
    assert await adapter.validate(_platform(timeout_seconds=0), PlatformSession()) is False
    assert await adapter.validate(_platform(unknown="x"), PlatformSession()) is False


def test_credential_schema_rejects_half_admin_pair_at_save_time() -> None:
    """Console 保存时按 JSON Schema 拦截半套管理凭据，不必等到调 /api/admin/* 才报错。"""
    schema = MSSServerAdapter().credential_schema
    jsonschema.validate({"token": "t", "admin_username": "admin", "admin_password": "pw"}, schema)
    for half in (
        {"token": "t", "admin_username": "admin"},
        {"token": "t", "admin_password": "pw"},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(half, schema)


async def test_credential_rejects_half_admin_password() -> None:
    with pytest.raises(PlatformAuthError) as raised:
        await MSSServerAdapter().prepare_request(
            _platform(),
            None,
            _request("/api/admin/state", method="GET"),
            _secret(username="u", password="p", admin_username="admin"),
        )
    assert raised.value.code == "CREDENTIAL_INVALID"


def test_registry_exposes_mss_server_as_credential_adapter() -> None:
    from muad_console_platform.application.platform_adapter_service import build_default_registry

    registry = build_default_registry()
    adapter = registry.get("mss-server")
    assert adapter.session_mode == SessionMode.NONE
    # 既有适配器仍在，行为不变。
    assert registry.get("generic-http").session_mode == SessionMode.NONE
    assert registry.get("mss-session").session_mode == SessionMode.SESSION
