import importlib.util
import json
import secrets
import threading
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from jsonschema import ValidationError as SchemaValidationError
from jsonschema import validate
from muad_platform_sdk import (
    MSSAdapter,
    PlatformAuthError,
    PlatformConfig,
    PlatformRequest,
    PlatformTarget,
    SecretValue,
)
from muad_platform_sdk.adapter.mss_config import MSSSettings
from pydantic import ValidationError

pytestmark = pytest.mark.integration


@pytest.fixture
def platform_server():
    spec = importlib.util.spec_from_file_location(
        "platform_server_server", Path(__file__).parents[2] / "tests/sdk/platform_server.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ak, sk = secrets.token_hex(12), secrets.token_hex(24)
    server = module.AuthPlatformServer(("127.0.0.1", 0), ak, sk)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    platform = PlatformConfig(
        key="platform_server",
        name="Test platform",
        resolver_type="BASE_URL",
        resolver_config={"base_url": f"http://127.0.0.1:{server.server_port}"},
        adapter_key="mss-session",
        adapter_config={"csrf_enabled": True},
        credential_mode="USER_ONLY",
    )
    yield server, platform, SecretValue(value=json.dumps({"ak": ak, "sk": sk}), version="1")
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("profile", [("MSSP-ADAPTER", "X-CSRFToken"), ("MSSW-ADAPTER", "x-csrf-token")])
async def test_real_login_validate_query_revoke(platform_server, profile):
    server, platform, credential = platform_server
    platform = platform.model_copy(
        update={
            "adapter_config": {**platform.adapter_config, "branch_tag": profile[0], "csrf_header": profile[1],
                "login_headers": {"traceid": "old-trace"},}
        }
    )
    if profile[0] == "MSSW-ADAPTER":
        platform.adapter_config["login_sign_path"] = server.sign_path
    adapter = MSSAdapter()
    session = await adapter.authenticate(platform, credential)
    session_trace_ids = [UUID(trace) for [trace] in server.request_trace_headers]
    assert len(session_trace_ids) == 2
    assert len(set(session_trace_ids)) == 2
    assert all(trace.version == 4 for trace in session_trace_ids)
    assert server.last_branch_tag == profile[0]
    assert server.last_login_raw == b""
    assert json.loads(credential.value)["sk"] not in server.last_login_raw.decode()
    assert await adapter.validate(platform, session)
    [trace] = server.request_trace_headers[-1]
    health_trace = UUID(trace)
    assert health_trace.version == 4
    assert health_trace not in session_trace_ids
    request = PlatformRequest(
        target=PlatformTarget(method="GET", path="/events"), payload={"company_id": "123"}
    )
    prepared = await adapter.prepare_request(platform, session, request, None)
    assert prepared.headers[platform.adapter_config.get("csrf_header", "X-CSRFToken")] == server.csrf_token
    async with httpx.AsyncClient() as client:
        response = await client.get(prepared.url, headers=prepared.headers)
    assert response.json() == {"code": 0}
    assert "company_id=123" in prepared.url
    assert credential.value not in repr(session)
    server.sessions.clear()
    assert not await adapter.validate(platform, session)


async def test_wrong_sk_rejected_even_http_200(platform_server):
    _, platform, credential = platform_server
    data = json.loads(credential.value)
    data["sk"] = secrets.token_hex(24)
    with pytest.raises(PlatformAuthError, match="AUTH_REJECTED"):
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(data), version="2"))


async def test_changed_platform_and_cross_origin_refused(platform_server):
    _, platform, credential = platform_server
    adapter = MSSAdapter()
    session = await adapter.authenticate(platform, credential)
    changed = platform.model_copy(update={"adapter_config": {"timezone": "+00:00"}})
    assert not await adapter.validate(changed, session)
    request = PlatformRequest(target=PlatformTarget(method="GET", path="https://other.invalid/events"))
    with pytest.raises(PlatformAuthError, match="TARGET_INVALID"):
        await adapter.prepare_request(platform, session, request, None)


async def test_failed_login_carries_the_platform_reason(platform_server, caplog):
    """业务 code≠0（HTTP 200）：失败原因要带回 http_status/business_code/平台 msg。"""
    server, platform, credential = platform_server
    server.reject_message = "签名校验失败"
    data = json.loads(credential.value)
    data["sk"] = secrets.token_hex(24)
    with pytest.raises(PlatformAuthError) as caught:
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(data), version="2"))
    [trace] = server.request_trace_headers[-1]
    assert UUID(trace).version == 4
    assert f"stage=login business_trace_id={trace}" in caplog.text
    assert data["sk"] not in caplog.text
    assert caught.value.code == "PLATFORM_AUTH_REJECTED"
    assert caught.value.detail == {
        "http_status": 200,
        "business_code": 9348,
        "message": "签名校验失败",
    }


async def test_http_error_carries_status_and_platform_message(platform_server):
    """HTTP 非 2xx：带状态码与平台原文（5xx 仍可重试）。"""
    server, platform, credential = platform_server
    server.reject_status = 502
    server.reject_code = 0
    server.reject_message = "gateway exploded"
    data = json.loads(credential.value)
    data["sk"] = secrets.token_hex(24)
    with pytest.raises(PlatformAuthError) as caught:
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(data), version="2"))
    assert caught.value.code == "PLATFORM_HTTP_ERROR"
    assert caught.value.retryable is True
    assert caught.value.detail == {"http_status": 502, "message": "gateway exploded"}


async def test_platform_reason_never_echoes_the_submitted_credentials(platform_server):
    """平台把 ak/sk 回显在错误里：进入 detail 前必须替换成 ***。"""
    server, platform, credential = platform_server
    data = json.loads(credential.value)
    wrong_sk = secrets.token_hex(24)
    data["sk"] = wrong_sk
    server.reject_message = f"签名错误 ak={data['ak']} sk={wrong_sk}"
    with pytest.raises(PlatformAuthError) as caught:
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(data), version="2"))
    message = caught.value.detail["message"]
    assert data["ak"] not in message and wrong_sk not in message
    assert message.count("***") == 2


async def test_platform_reason_never_echoes_the_csrf_token(platform_server):
    """平台把本次 CSRF token 回显在错误里：进入 detail 前必须替换成 ***。"""
    server, platform, credential = platform_server
    data = json.loads(credential.value)
    data["sk"] = secrets.token_hex(24)
    server.reject_message = f"csrf={server.csrf_token} repeated={server.csrf_token}"
    with pytest.raises(PlatformAuthError) as caught:
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(data), version="2"))
    message = caught.value.detail["message"]
    assert server.csrf_token not in message
    assert message.count("***") == 2


async def test_platform_reason_is_bounded(platform_server):
    """原文只用于定位：超长一律截断到上限。"""
    server, platform, credential = platform_server
    server.reject_message = "x" * 4000
    data = json.loads(credential.value)
    data["sk"] = secrets.token_hex(24)
    with pytest.raises(PlatformAuthError) as caught:
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(data), version="2"))
    assert len(caught.value.detail["message"]) == 512


def test_schema_parity_custom_credentials():
    validate({"body": {"account": "example", "nested": {"flags": [True, 3]}}}, MSSAdapter.credential_schema)
    validate({"auth_mode": "json", "login_body": {"region": "example"}}, MSSAdapter.platform_config_schema)


@pytest.mark.contract
def test_login_sign_path_schema_accepts_omission_and_explicit_path():
    schema = MSSAdapter.platform_config_schema
    assert "default" not in schema["properties"]["login_sign_path"]
    validate({}, schema)
    assert not MSSSettings.model_validate({}).login_sign_path
    path = "/v1/certification/login_agent"
    validate({"login_sign_path": path}, schema)
    assert MSSSettings.model_validate({"login_sign_path": path}).login_sign_path == path


@pytest.mark.contract
@pytest.mark.parametrize("value", ["", None, 17, True])
def test_login_sign_path_schema_rejects_invalid_explicit_values(value: object):
    config = {"login_sign_path": value}
    with pytest.raises(SchemaValidationError):
        validate(config, MSSAdapter.platform_config_schema)
    with pytest.raises(ValidationError):
        MSSSettings.model_validate(config)


@pytest.mark.parametrize(
    ("request_prefix", "sign_prefix"),
    [("/gateway/mss-auth-acl-service", "/mss-auth-acl-service"), ("/mss-auth-acl-service", "")],
    ids=["legacy-gateway", "sit-direct"],
)
async def test_mssw_login_with_gateway_and_direct_paths(platform_server, request_prefix, sign_prefix):
    server, platform, credential = platform_server
    endpoint = "/v1/certification/login_agent"
    server.login_path = request_prefix + endpoint
    server.sign_path = sign_prefix + endpoint
    target = server.login_path + "?b=2&a=1"
    config = {
        **platform.adapter_config,
        "branch_tag": "MSSW-ADAPTER",
        "session_endpoint": target,
        "login_body": {"agent": "test"},
        "login_sign_path": server.sign_path,
    }
    platform = platform.model_copy(update={"adapter_config": config})
    adapter = MSSAdapter()

    session = await adapter.authenticate(platform, credential)

    assert server.login_targets == [target]
    assert server.last_login_body == {"agent": "test"}
    assert await adapter.validate(platform, session)


async def test_mssw_hmac_requires_login_sign_path(platform_server):
    server, platform, credential = platform_server
    platform = platform.model_copy(
        update={"adapter_config": {**platform.adapter_config, "branch_tag": "MSSW-ADAPTER"}}
    )

    with pytest.raises(PlatformAuthError, match="PLATFORM_CONFIG_INVALID"):
        await MSSAdapter().authenticate(platform, credential)

    assert not server.request_trace_headers


async def test_mssp_hmac_continues_using_its_gateway_sign_path(platform_server):
    server, platform, credential = platform_server
    platform = platform.model_copy(
        update={"adapter_config": {**platform.adapter_config, "login_sign_path": "/different-path"}}
    )

    session = await MSSAdapter().authenticate(platform, credential)

    assert server.login_targets == [server.login_path]
    assert server.last_branch_tag == "MSSP-ADAPTER"
    assert await MSSAdapter().validate(platform, session)


async def test_custom_json_login_body(platform_server):
    server, platform, _ = platform_server
    server.json_login = True
    server.expected_login_body = {"region": "user", "nested": {"scopes": ["read"]}, "enabled": True}
    platform = platform.model_copy(
        update={
            "adapter_config": {
                "csrf_enabled": True,
                "auth_mode": "json",
                "branch_tag": "MSSW-ADAPTER",
                "login_body": {"region": "platform", "enabled": True},
            }
        }
    )
    secret = SecretValue(
        value=json.dumps({"body": {"region": "user", "nested": {"scopes": ["read"]}}}), version="1"
    )
    session = await MSSAdapter().authenticate(platform, secret)
    assert server.last_login_body == server.expected_login_body
    assert "Authorization" not in server.last_login_headers
    assert await MSSAdapter().validate(platform, session)
    assert secret.value not in repr(session)


async def test_incorrect_ak_and_missing_config_in_credentials(platform_server):
    _, platform, original = platform_server
    payload = json.loads(original.value)
    payload["ak"] = "unknown-account"
    with pytest.raises(PlatformAuthError, match="AUTH_REJECTED"):
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(payload), version="2"))
    payload["baseUrl"] = platform.resolver_config["base_url"]
    payload.pop("ak")
    with pytest.raises(PlatformAuthError, match="CREDENTIAL_INVALID"):
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(payload), version="3"))


async def test_nonce_replay_and_timestamp(platform_server):
    import time

    from muad_platform_sdk.adapter.mss_signing import login_authorization

    server, platform, credential = platform_server
    url = platform.resolver_config["base_url"] + "/gateway/mss-auth-acl-service/v1/certification/login_agent"
    data = json.loads(credential.value)
    headers = {
        "Content-Type": "application/json",
        "X-Branch-Tag": "MSSW-ADAPTER",
        "Agent-Nonce": secrets.token_hex(16),
        "x-csrftoken": server.csrf_token,
    }
    headers["Authorization"] = login_authorization(url, data["ak"], data["sk"], int(time.time()))
    async with httpx.AsyncClient() as client:
        assert (await client.post(url, headers=headers, content=b"")).json()["code"] == 0
        assert (await client.post(url, headers=headers, content=b"")).json()["code"] == 9348
        headers["Agent-Nonce"] = secrets.token_hex(16)
        headers["Authorization"] = login_authorization(url, data["ak"], data["sk"], int(time.time()) - 120)
        assert (await client.post(url, headers=headers, content=b"")).json()["code"] == 9348


async def test_cookie_path_and_expiry(platform_server):
    from datetime import UTC, datetime, timedelta

    _, platform, credential = platform_server
    adapter = MSSAdapter()
    session = await adapter.authenticate(platform, credential)
    session.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert not await adapter.validate(platform, session)
    session.expires_at = datetime.now(UTC) + timedelta(seconds=100)
    cookies = json.loads(session.cookie)
    for cookie in cookies:
        cookie["path"] = "/private"
    session.cookie = json.dumps(cookies)
    with pytest.raises(PlatformAuthError, match="SESSION_EXPIRED"):
        await adapter.prepare_request(
            platform, session, PlatformRequest(target=PlatformTarget(method="GET", path="/public")), None
        )


def test_console_registry_exposes_real_adapters():
    from muad_console_platform.application.platform_adapter_service import build_default_registry

    registry = build_default_registry(("mss-session",))
    assert isinstance(registry.get("mss-session"), MSSAdapter)
    assert [a.key for a in registry.list()].count("mss-session") == 1
    assert not any(a.key in {"mssp-hmac-session", "mssw-hmac-session"} for a in registry.list())


async def test_csrf_only_is_not_login(platform_server):
    server, platform, credential = platform_server
    server.issue_login_cookie = False
    with pytest.raises(PlatformAuthError, match="LOGIN_NO_COOKIE"):
        await MSSAdapter().authenticate(platform, credential)


async def test_business_request_without_csrf_rejected(platform_server):
    _, platform, credential = platform_server
    adapter = MSSAdapter()
    session = await adapter.authenticate(platform, credential)
    request = PlatformRequest(target=PlatformTarget(method="GET", path="/events"))
    prepared = await adapter.prepare_request(platform, session, request, None)
    del prepared.headers[platform.adapter_config.get("csrf_header", "X-CSRFToken")]
    async with httpx.AsyncClient() as client:
        response = await client.get(prepared.url, headers=prepared.headers)
    assert response.status_code == 401


async def test_explicit_body_is_signed_and_secrets_stay_out_of_request_body(platform_server):
    server, platform, original = platform_server
    payload = json.loads(original.value)
    payload.update(
        {
            "body": {"region": "user", "options": {"scopes": ["read"]}},
            "headers": {"X-Custom-Account": "private-account", "Authorization": "must-be-replaced"},
        }
    )
    platform = platform.model_copy(
        update={
            "adapter_config": {
                "csrf_enabled": True,
                "login_body": {"region": "public", "enabled": True},
                "login_headers": {"X-Custom-Region": "public-region"},
            }
        }
    )
    session = await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(payload), version="2"))
    assert server.last_login_body == {"region": "user", "options": {"scopes": ["read"]}, "enabled": True}
    headers = httpx.Headers(server.last_login_headers)
    assert headers["X-Custom-Account"] == "private-account"
    assert headers["X-Custom-Region"] == "public-region"
    assert headers["Authorization"].startswith("algorithm=HMAC-SHA256")
    assert payload["sk"] not in server.last_login_raw.decode()
    assert payload["ak"] not in server.last_login_raw.decode()
    assert "private-account" not in repr(session)


async def test_unknown_top_level_credential_is_rejected_before_login(platform_server):
    server, platform, original = platform_server
    payload = {**json.loads(original.value), "unmapped_field": "value"}
    with pytest.raises(PlatformAuthError, match="CREDENTIAL_INVALID"):
        await MSSAdapter().authenticate(platform, SecretValue(value=json.dumps(payload), version="2"))
    assert not server.sessions
