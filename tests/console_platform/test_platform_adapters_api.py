from __future__ import annotations

import uuid

from httpx import AsyncClient
from muad_console_platform.main import app

from console_platform.conftest import TenantContext
from console_platform.test_users_api import _headers


async def test_list_and_get_adapter_metadata(client: AsyncClient, tenant: TenantContext) -> None:
    listing = await client.get("/api/v1/platform-adapters", headers=_headers(tenant))
    assert listing.status_code == 200
    data = listing.json()["data"]
    assert data["page"] == 1
    assert data["total"] == 3
    entries = {item["key"]: item for item in data["items"]}
    assert set(entries) == {"generic-http", "mss-session", "mss-server"}
    entry = entries["generic-http"]
    assert entry["key"] == "generic-http"
    assert entry["session_mode"] == "NONE"
    assert entry["credential_schema"]["properties"]["token"]["x-secret"] is True
    assert "auth_scheme" in entry["platform_config_schema"]["properties"]

    detail = await client.get("/api/v1/platform-adapters/generic-http", headers=_headers(tenant))
    assert detail.status_code == 200
    assert detail.json()["data"] == entry

    mss = entries["mss-session"]
    assert mss["session_mode"] == "SESSION"
    assert mss["version"] == "2"
    assert set(mss["credential_schema"]["properties"]) == {"ak", "sk", "headers", "body"}
    mss_detail = await client.get("/api/v1/platform-adapters/mss-session", headers=_headers(tenant))
    assert mss_detail.status_code == 200
    assert mss_detail.json()["data"] == mss

    server = entries["mss-server"]
    # 不换票：ticket 由人在管理台签发后透传，凭证注入只负责鉴权头。
    assert server["session_mode"] == "NONE"
    assert server["credential_schema"]["properties"]["token"]["x-secret"] is True
    assert set(server["credential_schema"]["properties"]) == {
        "token",
        "username",
        "password",
        "admin_username",
        "admin_password",
        "admin_token",
    }
    assert "session_endpoint" in server["platform_config_schema"]["properties"]
    server_detail = await client.get(
        "/api/v1/platform-adapters/mss-server", headers=_headers(tenant)
    )
    assert server_detail.status_code == 200
    assert server_detail.json()["data"] == server


async def test_e01_unknown_adapter_key_returns_platform_adapter_not_found(
    client: AsyncClient, tenant: TenantContext
) -> None:
    response = await client.get("/api/v1/platform-adapters/not-registered", headers=_headers(tenant))
    assert response.status_code == 404
    assert response.json()["code"] == "PLATFORM_ADAPTER_NOT_FOUND"


async def test_e01_create_with_unregistered_adapter_key_does_not_persist(
    client: AsyncClient, tenant: TenantContext
) -> None:
    key = f"platform-{uuid.uuid4().hex[:8]}"
    response = await client.post(
        "/api/v1/project-platforms",
        json={
            "key": key,
            "name": "Unknown Adapter Platform",
            "resolver_type": "BASE_URL",
            "resolver_config": {"base_url": "https://api.example.com"},
            "adapter_key": "not-registered",
            "adapter_config": {},
            "credential_mode": "NONE",
            "enabled": True,
        },
        headers=_headers(tenant),
    )
    assert response.status_code == 404
    assert response.json()["code"] == "PLATFORM_ADAPTER_NOT_FOUND"

    listing = await client.get("/api/v1/project-platforms", params={"keyword": key}, headers=_headers(tenant))
    assert listing.json()["data"]["total"] == 0


async def test_page_size_out_of_range_is_rejected(client: AsyncClient, tenant: TenantContext) -> None:
    response = await client.get(
        "/api/v1/platform-adapters", params={"page_size": 101}, headers=_headers(tenant)
    )
    assert response.status_code == 422
    assert app.state.platform_adapters.get("generic-http").key == "generic-http"
