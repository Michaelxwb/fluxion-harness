"""[FEAT-01] 定时准入材料冻结的池成员版本必须来自 model_credential.revision。"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from httpx import AsyncClient
from muad_console_platform.infrastructure.db import get_engine, get_session_factory
from muad_console_platform.infrastructure.models.control import (
    ModelCredential,
    ModelDeployment,
)
from muad_console_platform.infrastructure.repositories.model_deployment_repository import (
    ModelDeploymentRepository,
)
from sqlalchemy import event, update

from console_internal.conftest import TenantContext
from tests.internal_service import internal_service_token, service_headers  # noqa: F401

URL = "/internal/runtime/schedule-admission-materials"


async def test_admission_material_freezes_credential_revision_not_deployment_revision(
    client: AsyncClient, tenant: TenantContext
) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            update(ModelCredential)
            .where(ModelCredential.id == tenant.model_credential_id)
            .values(revision=3)
        )
        await session.execute(
            update(ModelDeployment)
            .where(ModelDeployment.id == tenant.model_deployment_id)
            .values(revision=9)
        )
        await session.commit()

    response = await client.post(
        URL,
        json={
            "agent_id": str(tenant.agent_id),
            "actor_user_id": str(tenant.actor_user_id),
            "mode": "AGENTIC",
            "tool_allowlist": [],
        },
        headers=service_headers(tenant.tenant_id),
    )
    assert response.status_code == 200, response.text
    materials = response.json()["data"]
    members = materials["model"]["pool_members"]
    assert len(members) >= 1
    member = next(
        item
        for item in members
        if item["deployment_id"] == str(tenant.model_deployment_id)
    )
    assert member["revision"] == 3
    assert member["revision"] != 9
    assert tenant.model_api_key not in response.text


async def test_member_list_with_credential_revision_uses_one_join_query(
    tenant: TenantContext,
) -> None:
    engine = get_engine()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        if "model_deployment" in statement:
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with get_session_factory()() as session:
            rows = await ModelDeploymentRepository(
                session
            ).list_members_with_credential_revision(tenant.tenant_id, tenant.model_id)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert statements and len(statements) == 1
    assert "JOIN" in statements[0].upper()
    assert "model_credential" in statements[0]
    assert any(
        deployment.id == tenant.model_deployment_id and revision == 1
        for deployment, revision in rows
    )
    assert all(
        isinstance(deployment, ModelDeployment) and isinstance(revision, int)
        for deployment, revision in rows
    )
