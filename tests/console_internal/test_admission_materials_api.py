"""[受理合并取数] 一次请求取齐定义、平台设置快照与当前认证值。

真实边界（业务路径不 mock）：经 `ASGITransport(app=app)` 走真实路由与真实
`require_service_identity`，定义/设置/凭据都来自真实 `ResolveService` /
`PlatformSettingsService` / `resolve_runtime_credentials`（与三个单点端点同一实现）。
"""

from __future__ import annotations

import re
import uuid

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_console_platform.application.model_credential_service import compute_api_key_digest
from muad_console_platform.infrastructure.db import get_engine, get_session_factory
from muad_console_platform.infrastructure.models.control import ModelCredential, ModelDeployment
from sqlalchemy.engine import Connection, ExecutionContext

from console_internal.conftest import PROVIDER_KEY, TenantContext
from tests.internal_service import internal_service_token, service_headers  # noqa: F401  (fixture 注册)

URL = "/internal/runtime/admission-materials"


def _payload(tenant: TenantContext, execution_id: uuid.UUID | None = None) -> dict[str, str]:
    return {
        "agent_id": str(tenant.agent_id),
        "actor_user_id": str(tenant.actor_user_id),
        "execution_id": str(execution_id or uuid.uuid4()),
        "channel": "WEBCHAT",
    }


async def test_returns_definition_settings_and_credentials_in_one_call(
    client: AsyncClient, tenant: TenantContext
) -> None:
    response = await client.post(
        URL, json=_payload(tenant), headers=service_headers(tenant.tenant_id)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == "0"
    data = body["data"]

    definition = data["definition"]
    assert definition["agent"]["id"] == str(tenant.agent_id)
    assert definition["model"]["id"] == str(tenant.model_id)
    assert definition["skills"] == []
    assert definition["mcp_servers"] == []

    # 未植入平台设置版本 ⇒ schema 默认（与单点端点同一读法）。
    assert data["settings_revision"] == 0
    assert isinstance(data["settings"], dict) and data["settings"]

    credentials = data["credentials"]
    assert credentials["model"]["model_id"] == str(tenant.model_id)
    assert credentials["model"]["api_key"] == tenant.model_api_key
    assert credentials["mcp_servers"] == []


async def test_requires_service_identity(client: AsyncClient, tenant: TenantContext) -> None:
    response = await client.post(
        URL, json=_payload(tenant), headers={"X-Tenant-Id": tenant.tenant_id}
    )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


@pytest.mark.parametrize("field", ("agent_id", "actor_user_id", "execution_id"))
async def test_rejects_missing_identity_fields(
    client: AsyncClient, tenant: TenantContext, field: str
) -> None:
    payload = _payload(tenant)
    payload.pop(field)
    response = await client.post(
        URL, json=payload, headers=service_headers(tenant.tenant_id)
    )
    assert response.status_code == 422
    assert response.json()["code"] == "COMMON_VALIDATION_ERROR"


async def _add_first_member(tenant: TenantContext) -> tuple[uuid.UUID, uuid.UUID]:
    secret = uuid.uuid4().hex
    async with get_session_factory()() as session, session.begin():
        credential = ModelCredential(
            tenant_id=tenant.tenant_id,
            key=f"additional-{uuid.uuid4()}",
            provider_key=PROVIDER_KEY,
            base_url=tenant.model_base_url,
            api_key=secret,
            api_key_digest=compute_api_key_digest(secret),
            max_inflight=8,
        )
        session.add(credential)
        await session.flush()
        member = ModelDeployment(
            tenant_id=tenant.tenant_id,
            key=f"first-{uuid.uuid4()}",
            model_id=tenant.model_id,
            credential_id=credential.id,
            weight=1,
        )
        session.add(member)
        await session.flush()
        return member.id, credential.id


@pytest.mark.parametrize("multiple", [False, True])
async def test_materials_resolve_model_and_credential_once(
    client: AsyncClient, tenant: TenantContext, multiple: bool
) -> None:
    """合并受理只读一份定义、一次选择、一次设置，选择时仅关联模型校验归属。"""
    expected = (tenant.model_deployment_id, tenant.model_credential_id)
    if multiple:
        expected = await _add_first_member(tenant)
    watched = {"model_definition", "model_deployment", "model_credential", "platform_setting"}
    reads: list[tuple[str, set[str], set[str]]] = []
    guarded: list[bool] = []
    engine = get_engine().sync_engine

    @sa.event.listens_for(engine, "before_cursor_execute")
    def _capture(
        conn: Connection, cursor: object, statement: str, parameters: object,
        context: ExecutionContext, executemany: bool,
    ) -> None:
        sql = " ".join(statement.lower().split())
        if not sql.startswith("select "):
            return
        sources = re.findall(r"\b(?:from|join) control\.(\w+)\b", sql)
        if not watched.intersection(sources):
            return
        columns, _, source = sql.partition(" from ")
        projected = set(re.findall(r"\bcontrol\.(\w+)\.", columns))
        reads.append((sources[0], set(sources), projected))
        if "model_definition" in sources:
            guarded.append(
                "control.model_definition.tenant_id =" in source
                and "control.model_definition.is_deleted is false" in source
            )

    try:
        response = await client.post(URL, json=_payload(tenant), headers=service_headers(tenant.tenant_id))
    finally:
        sa.event.remove(engine, "before_cursor_execute", _capture)

    assert response.status_code == 200
    selected = response.json()["data"]["credentials"]["model"]
    assert (uuid.UUID(selected["deployment_id"]), uuid.UUID(selected["credential_id"])) == expected
    assert len(reads) == 3
    assert ("model_definition", {"model_definition"}, {"model_definition"}) in reads
    member = {"model_deployment", "model_credential"}
    assert ("model_deployment", member | {"model_definition"}, member) in reads
    assert ("platform_setting", {"platform_setting"}, {"platform_setting"}) in reads
    assert guarded == [True, True]
