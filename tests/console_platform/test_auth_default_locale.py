"""Console auth exposes the tenant default locale for API `msg`, not the page locale."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_console_platform.application.audit_service import AuditActor
from muad_console_platform.application.platform_settings_service import PlatformSettingsService
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.control import PlatformSetting
from muad_contracts.platform_settings import LocaleSettings, default_platform_settings

from console_platform.conftest import TenantContext

pytestmark = pytest.mark.integration


async def _save_locale(tenant_id: str, locale: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        service = PlatformSettingsService(session)
        revision = (await service.read_current(tenant_id)).revision
        settings = replace(
            default_platform_settings(),
            locale=replace(LocaleSettings(), default_locale=locale),
        )
        await service.save(tenant_id, AuditActor(account_id=uuid.uuid4()), revision, settings)
        await session.commit()


async def _cleanup(tenant_id: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            sa.delete(PlatformSetting).where(PlatformSetting.tenant_id == tenant_id)
        )
        await session.commit()


async def test_me_exposes_tenant_default_locale(client: AsyncClient, tenant: TenantContext) -> None:
    try:
        await _save_locale(tenant.tenant_id, "en-US")
        response = await client.get("/api/v1/auth/me")

        assert response.status_code == 200
        assert response.json()["data"]["default_locale"] == "en-US"
    finally:
        await _cleanup(tenant.tenant_id)
