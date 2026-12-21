"""[FEAT-03] 非 AGENTIC 模式只冻结模型身份，不依赖模型凭据/成员池/摘要。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from muad_api import AppError
from muad_console_platform.application.resolve_service import ScheduleResolveService
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.control import ModelDefinition
from muad_contracts import (
    ScheduleMode,
    SnapshotAgent,
    SnapshotModel,
    build_schedule_snapshot,
    load_schedule_snapshot,
)

from console_internal.conftest import PROVIDER_KEY, TenantContext


async def _seed_credentialless_model(tenant: TenantContext) -> uuid.UUID:
    async with get_session_factory()() as session:
        model = ModelDefinition(
            tenant_id=tenant.tenant_id,
            key=f"no-credential-{uuid.uuid4()}",
            name="No Credential Model",
            protocol="OPENAI",
            model_id="gpt-no-credential",
            provider_key=PROVIDER_KEY,
            revision=3,
            enabled=True,
        )
        session.add(model)
        await session.commit()
        return model.id


def _forbidden(name: str) -> Callable[..., Any]:
    async def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"non-AGENTIC material lookup must not call {name}")

    return fail


@pytest.mark.asyncio
async def test_non_agentic_material_reads_only_model_identity(
    tenant: TenantContext,
) -> None:
    async with get_session_factory()() as session:
        service = ScheduleResolveService(session)
        service._deployments.list_members_with_credential_revision = _forbidden(
            "list_members_with_credential_revision"
        )
        service._deployments.find_execution_selection = _forbidden(
            "find_execution_selection"
        )
        service._summary_model = _forbidden("_summary_model")

        for model_id in (
            tenant.model_id,
            tenant.disabled_model_id,
            tenant.deleted_model_id,
        ):
            for mode in (ScheduleMode.SKILL, ScheduleMode.REMINDER):
                material = await service._model_materials(
                    tenant.tenant_id,
                    model_id,
                    mode=mode,
                    summary_ref="not-a-uuid",
                )
                assert material.id == model_id
                assert material.pool_members == []
                assert material.summary_model is None
                assert material.deployment_id is None
                assert material.base_url is None
                assert material.model_id
                assert material.protocol == "OPENAI"

                snapshot_model = SnapshotModel.model_validate(
                    {
                        "id": str(material.id),
                        "revision": material.revision,
                        "model_json": {
                            "model_id": material.model_id,
                            "protocol": material.protocol,
                            "params": material.params,
                        },
                        "pool_members": material.pool_members,
                        "summary_model": material.summary_model,
                    }
                )
                assert snapshot_model.pool_members == []
                assert snapshot_model.summary_model is None
                assert "api_key" not in snapshot_model.model_dump(mode="json")


@pytest.mark.asyncio
async def test_non_agentic_identity_builds_valid_v4_reminder_snapshot(
    tenant: TenantContext,
) -> None:
    async with get_session_factory()() as session:
        service = ScheduleResolveService(session)
        material = await service._model_materials(
            tenant.tenant_id,
            tenant.deleted_model_id,
            mode=ScheduleMode.REMINDER,
        )
    snapshot = build_schedule_snapshot(
        mode=ScheduleMode.REMINDER,
        agent=SnapshotAgent(
            id=tenant.agent_id,
            key=tenant.agent_key,
            revision=tenant.agent_revision,
            instructions=tenant.agent_instructions,
            runtime_config={},
        ),
        model=SnapshotModel(
            id=material.id,
            revision=material.revision,
            model_json={
                "model_id": material.model_id,
                "protocol": material.protocol,
                "params": material.params,
            },
            pool_members=material.pool_members,
            summary_model=material.summary_model,
        ),
        max_snapshot_bytes=100_000,
    )
    loaded = load_schedule_snapshot(snapshot)
    assert loaded.model.id == material.id
    assert loaded.model.pool_members == []
    assert loaded.model.summary_model is None


@pytest.mark.asyncio
async def test_agentic_still_requires_enabled_executable_model_and_summary(
    tenant: TenantContext,
) -> None:
    credentialless_id = await _seed_credentialless_model(tenant)
    async with get_session_factory()() as session:
        service = ScheduleResolveService(session)
        cases: list[tuple[uuid.UUID, Any, str, str]] = [
            (
                tenant.disabled_model_id,
                None,
                "MODEL_DISABLED",
                "CONFIGURE_AGENT_MODEL",
            ),
            (
                tenant.deleted_model_id,
                None,
                "MODEL_MISSING",
                "CONFIGURE_AGENT_MODEL",
            ),
            (
                uuid.uuid4(),
                None,
                "MODEL_MISSING",
                "CONFIGURE_AGENT_MODEL",
            ),
            (
                credentialless_id,
                None,
                "CREDENTIAL_MISSING",
                "RESTORE_MODEL_CREDENTIAL",
            ),
            (
                tenant.model_id,
                "not-a-uuid",
                "MODEL_MISSING",
                "CONFIGURE_AGENT_MODEL",
            ),
        ]
        for model_id, summary_ref, admission_code, repair in cases:
            with pytest.raises(AppError) as caught:
                await service._model_materials(
                    tenant.tenant_id,
                    model_id,
                    mode=ScheduleMode.AGENTIC,
                    summary_ref=summary_ref,
                )
            assert caught.value.data["admission_code"] == admission_code
            assert caught.value.data["repair"] == repair

        valid = await service._model_materials(
            tenant.tenant_id,
            tenant.model_id,
            mode=ScheduleMode.AGENTIC,
        )
        assert valid.deployment_id == tenant.model_deployment_id
        assert valid.base_url == tenant.model_base_url
        assert valid.pool_members
        assert valid.summary_model is None


@pytest.mark.asyncio
async def test_non_agentic_model_row_absence_still_fails(tenant: TenantContext) -> None:
    async with get_session_factory()() as session:
        service = ScheduleResolveService(session)
        for mode in (ScheduleMode.SKILL, ScheduleMode.REMINDER):
            with pytest.raises(AppError) as caught:
                await service._model_materials(
                    tenant.tenant_id,
                    uuid.uuid4(),
                    mode=mode,
                )
            assert caught.value.data["admission_code"] == "MODEL_MISSING"
            assert caught.value.data["repair"] == "CONFIGURE_AGENT_MODEL"
