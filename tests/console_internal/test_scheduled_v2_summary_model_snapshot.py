"""[FEAT-02] 定时 AGENTIC 摘要模型准入：完整 SnapshotModel 形状与显式失败。"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import sqlalchemy as sa
from httpx import AsyncClient
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.control import (
    AgentDefinition,
    ModelCredential,
    ModelDefinition,
    ModelDeployment,
)
from muad_contracts import SnapshotModel

from console_internal.conftest import PROVIDER_KEY, TenantContext
from tests.internal_service import internal_service_token, service_headers  # noqa: F401

URL = "/internal/runtime/schedule-admission-materials"
SUMMARY_API_KEY = "sk-summary-secret-must-not-leak"
SUMMARY_BASE_URL = "https://summary.example.com/v1"


async def _set_summary_ref(tenant: TenantContext, model_ref: Any) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            sa.update(AgentDefinition)
            .where(AgentDefinition.id == tenant.agent_id)
            .values(
                runtime_config={
                    "compaction": {"summary": {"enabled": True, "model_ref": model_ref}}
                }
            )
        )
        await session.commit()


async def _seed_model(
    tenant: TenantContext,
    *,
    enabled: bool = True,
    is_deleted: bool = False,
    with_credential: bool = True,
) -> uuid.UUID:
    async with get_session_factory()() as session:
        model = ModelDefinition(
            tenant_id=tenant.tenant_id,
            key=f"summary-{uuid.uuid4()}",
            name="Summary Model",
            protocol="OPENAI",
            model_id="gpt-summary",
            provider_key=PROVIDER_KEY,
            params_json={"temperature": 0.1, "max_tokens": 512},
            revision=4,
            enabled=enabled,
            is_deleted=is_deleted,
        )
        session.add(model)
        await session.flush()
        if with_credential:
            api_key = f"{SUMMARY_API_KEY}-{uuid.uuid4()}"
            credential = ModelCredential(
                tenant_id=tenant.tenant_id,
                key=f"summary-cred-{uuid.uuid4()}",
                provider_key=PROVIDER_KEY,
                base_url=SUMMARY_BASE_URL,
                api_key=api_key,
                api_key_digest=hashlib.sha256(api_key.encode()).hexdigest(),
                max_inflight=8,
                revision=6,
            )
            session.add(credential)
            await session.flush()
            session.add(
                ModelDeployment(
                    tenant_id=tenant.tenant_id,
                    key=f"summary-member-{uuid.uuid4()}",
                    model_id=model.id,
                    credential_id=credential.id,
                    weight=1,
                    revision=13,
                )
            )
        await session.commit()
        return model.id


def _request(tenant: TenantContext) -> dict[str, object]:
    return {
        "agent_id": str(tenant.agent_id),
        "actor_user_id": str(tenant.actor_user_id),
        "mode": "AGENTIC",
        "tool_allowlist": [],
    }


async def test_summary_model_snapshot_is_complete_and_worker_parsable(
    client: AsyncClient, tenant: TenantContext
) -> None:
    from muad_agent_worker.application.agentic.model import ModelTarget

    summary_id = await _seed_model(tenant)
    await _set_summary_ref(tenant, str(summary_id))

    response = await client.post(
        URL, json=_request(tenant), headers=service_headers(tenant.tenant_id)
    )
    assert response.status_code == 200, response.text
    payload = response.json()["data"]["model"]["summary_model"]
    assert payload["id"] == str(summary_id)
    assert payload["revision"] == 4
    assert payload["deployment_id"]
    assert payload["summary_model"] is None
    assert payload["model_json"] == {
        "model_id": "gpt-summary",
        "protocol": "OPENAI",
        "params": {"temperature": 0.1, "max_tokens": 512},
        "base_url": SUMMARY_BASE_URL,
    }
    assert len(payload["pool_members"]) == 1
    member = payload["pool_members"][0]
    assert member["deployment_id"] == payload["deployment_id"]
    assert member["revision"] == 6, "池成员版本必须取凭据版本而非 deployment revision"
    assert member["revision"] != 13

    # 完整形状可直接被 Worker 的 SnapshotModel 恢复为摘要目标，而不是静默 None。
    parsed = SnapshotModel.model_validate(payload)
    target = ModelTarget.summary_from_snapshot(
        SnapshotModel(
            id=tenant.model_id,
            revision=tenant.model_revision,
            model_json={"model_id": tenant.model_model_id, "protocol": "OPENAI"},
            summary_model=payload,
        )
    )
    assert target is not None and target.model_id == parsed.id
    assert target.model_name == "gpt-summary"
    assert len(target.members) == 1 and target.members[0].revision == 6

    assert SUMMARY_API_KEY not in response.text
    assert tenant.model_api_key not in response.text


async def test_blank_summary_ref_freezes_none(client: AsyncClient, tenant: TenantContext) -> None:
    await _set_summary_ref(tenant, "  ")
    response = await client.post(
        URL, json=_request(tenant), headers=service_headers(tenant.tenant_id)
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["model"]["summary_model"] is None


async def test_unavailable_summary_model_is_explicit_permanent_error(
    client: AsyncClient, tenant: TenantContext
) -> None:
    disabled_id = await _seed_model(tenant, enabled=False)
    deleted_id = await _seed_model(tenant, is_deleted=True)
    credentialless_id = await _seed_model(tenant, with_credential=False)
    missing_id = uuid.uuid4()
    cases = [
        ("not-a-uuid", "MODEL_MISSING", "CONFIGURE_AGENT_MODEL"),
        (str(missing_id), "MODEL_MISSING", "CONFIGURE_AGENT_MODEL"),
        (str(disabled_id), "MODEL_DISABLED", "CONFIGURE_AGENT_MODEL"),
        (str(deleted_id), "MODEL_MISSING", "CONFIGURE_AGENT_MODEL"),
        (str(credentialless_id), "CREDENTIAL_MISSING", "RESTORE_MODEL_CREDENTIAL"),
    ]
    for model_ref, admission_code, repair in cases:
        await _set_summary_ref(tenant, model_ref)
        response = await client.post(
            URL, json=_request(tenant), headers=service_headers(tenant.tenant_id)
        )
        assert response.status_code >= 400, (model_ref, response.text)
        body = response.json()
        assert body["data"]["admission_code"] == admission_code, body
        assert body["data"]["repair"] == repair, body
        assert SUMMARY_API_KEY not in response.text
