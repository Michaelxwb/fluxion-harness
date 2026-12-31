"""平台业务请求桥：技能只给方法/路径/参数，凭证由父进程按 Console 解析注入。

覆盖桥帧校验、凭证与白名单头的注入边界；沙箱侧线协议由 `session_cli` 的 http 子命令承担。
"""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any

import httpx
import pytest
from muad_platform_sdk import PlatformConfig, SecretValue
from muad_platform_sdk import skill_access as skill_access_module
from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.session.manager import SessionRequest
from muad_platform_sdk.skill_access import SkillPlatformAccess, SkillPlatformContext
from muad_platform_sdk.skill_bridge import _http_request

pytestmark = pytest.mark.unit

CREDENTIAL = json.dumps({"username": "ai-user", "password": "ai-pass"})
TICKET = "mssb_ticket_value"


def _context(keys: tuple[str, ...] = ("mss-server",)) -> SkillPlatformContext:
    return SkillPlatformContext(
        tenant_id="tenant-bridge",
        actor_user_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        execution_type="RUN",
        platform_keys=keys,
        console_url="http://127.0.0.1:1",
        redis_url="redis://127.0.0.1:1",
        service_token="internal-token",
    )


class _Manager:
    async def acquire(self, request: SessionRequest):  # noqa: ANN001
        raise AssertionError("平台不换票，http 请求不应建立会话")


def _patch_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve(self, key: str, method: str, path: str):  # noqa: ANN001
        platform = PlatformConfig(
            key=key,
            name=key,
            resolver_type="BASE_URL",
            resolver_config={"base_url": "https://mss.example"},
            adapter_key="mss-server",
            adapter_config={},
            credential_mode="USER_ONLY",
        )
        request = SessionRequest(
            platform, "user:1", "1", "credential-1", SecretValue(value=CREDENTIAL, version="1")
        )
        return platform, request, _Manager()

    monkeypatch.setattr(SkillPlatformAccess, "resolve", resolve)


def _capture_client(
    monkeypatch: pytest.MonkeyPatch, *, status: int = 200, body: Any = None
) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body if body is not None else {"code": 0})

    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        if not kwargs.get("transport"):
            kwargs["transport"] = httpx.MockTransport(respond)
        return real(*args, **kwargs)

    monkeypatch.setattr(skill_access_module.httpx, "AsyncClient", factory)
    return seen


async def test_http_request_injects_credential_and_only_whitelisted_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(monkeypatch)
    seen = _capture_client(monkeypatch, body={"code": 0, "data": {"ok": True}})
    access = SkillPlatformAccess(_context())
    try:
        result = await access.http_request(
            key="mss-server",
            method="POST",
            path="/api/v1/ai/exec",
            body={"type": "exec"},
            headers={"X-Mss-Session-Ticket": TICKET, "Authorization": "Bearer leaked"},
        )
    finally:
        await access.close()

    assert result["status"] == 200
    assert json.loads(result["body"]) == {"code": 0, "data": {"ok": True}}
    assert result["truncated"] is False
    sent = seen[0]
    expected = "Basic " + base64.b64encode(b"ai-user:ai-pass").decode()
    assert sent.headers["Authorization"] == expected
    assert sent.headers["X-Mss-Session-Ticket"] == TICKET
    assert sent.url.host == "mss.example"
    assert json.loads(sent.content) == {"type": "exec"}


async def test_http_request_get_passes_payload_as_query(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolver(monkeypatch)
    seen = _capture_client(monkeypatch, body={"code": 0})
    access = SkillPlatformAccess(_context())
    try:
        await access.http_request(
            key="mss-server", method="GET", path="/api/v1/ai/result", query={"cmdId": "cmd-1"}
        )
    finally:
        await access.close()
    assert seen[0].method == "GET"
    assert seen[0].url.params["cmdId"] == "cmd-1"


async def test_http_request_keeps_non_2xx_as_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolver(monkeypatch)
    _capture_client(monkeypatch, status=401, body={"message": "bad credential"})
    access = SkillPlatformAccess(_context())
    try:
        result = await access.http_request(
            key="mss-server", method="POST", path="/api/v1/ai/exec", body={}
        )
    finally:
        await access.close()
    assert result["status"] == 401
    assert json.loads(result["body"])["message"] == "bad credential"


async def test_http_request_rejects_unauthorized_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolver(monkeypatch)
    _capture_client(monkeypatch)
    access = SkillPlatformAccess(_context(("mssp",)))
    try:
        with pytest.raises(PlatformAuthError) as raised:
            await access.http_request(key="mss-server", method="GET", path="/api/admin/state")
    finally:
        await access.close()
    assert raised.value.code == "PLATFORM_ACCESS_DENIED"


@pytest.mark.parametrize("path", ["//evil", "api/v1", "https://evil/x", "/a/../b", "/a b", ""])
async def test_http_request_rejects_abnormal_paths(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _patch_resolver(monkeypatch)
    _capture_client(monkeypatch)
    access = SkillPlatformAccess(_context())
    try:
        with pytest.raises(PlatformAuthError) as raised:
            await access.http_request(key="mss-server", method="POST", path=path)
    finally:
        await access.close()
    assert raised.value.code == "PLATFORM_HTTP_TARGET_REQUIRED"


async def test_http_frame_rejects_extra_fields_and_missing_platform() -> None:
    class _Access:
        async def http_request(self, **kwargs):  # noqa: ANN003
            return {"status": 200}

    extra_field = {"http": True, "platform": "mss-server", "method": "GET", "path": "/x", "extra": 1}
    assert await _http_request(_Access(), extra_field) == {"error": "invalid_arguments"}
    assert await _http_request(_Access(), {"http": True, "method": "GET", "path": "/x"}) == {
        "error": "invalid_arguments"
    }
    with_body = {"http": True, "platform": "mss-server", "method": "GET", "path": "/x", "body": "raw"}
    assert await _http_request(_Access(), with_body) == {"error": "invalid_arguments"}
    valid = {"http": True, "platform": "mss-server", "method": "GET", "path": "/x"}
    assert await _http_request(_Access(), valid) == {"status": 200}
