"""Terminal empty-text fallback uses the tenant locale, not the process default."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_contracts import DeliveryMessage
from muad_im_gateway.api.delivery import _render_message
from muad_im_gateway.application.ports import PlatformSettingsSnapshot
from muad_im_gateway.application.reply_locale import ReplyLocaleSettings
from redis.asyncio import Redis

MESSAGES_FILE = Path(__file__).resolve().parents[2] / "config/api-messages.yaml"
TENANT = "tenant-locale"


class _LocaleClient:
    def __init__(self, locale: str) -> None:
        self.locale = locale
        self.calls = 0

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        self.calls += 1
        return PlatformSettingsSnapshot(
            revision=1,
            settings={"locale": {"default_locale": self.locale}},
        )


class _FailingLocaleClient:
    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        raise AppError(str(ErrorCode.COMMON_INTERNAL_ERROR))


async def test_cancelled_terminal_uses_tenant_locale() -> None:
    client = _LocaleClient("en-US")
    catalog = MessageCatalog(MESSAGES_FILE)

    message = await _render_message(
        DeliveryMessage(type="terminal", text="", status="CANCELLED"),
        catalog,
        settings_client=client,
        tenant_id=TENANT,
    )

    assert message.text == "This run has been stopped."
    assert client.calls == 1


async def test_abandoned_terminal_uses_tenant_locale() -> None:
    client = _LocaleClient("en-US")
    catalog = MessageCatalog(MESSAGES_FILE)

    message = await _render_message(
        DeliveryMessage(type="terminal", text="", status="FAILED", error_code="RUN_ABANDONED"),
        catalog,
        settings_client=client,
        tenant_id=TENANT,
    )

    assert message.text == "The service was interrupted. Please resend your message."


async def test_locale_read_failure_falls_back_to_catalog_default() -> None:
    catalog = MessageCatalog(MESSAGES_FILE)

    message = await _render_message(
        DeliveryMessage(type="terminal", text="", status="CANCELLED"),
        catalog,
        settings_client=_FailingLocaleClient(),
        tenant_id=TENANT,
    )

    assert message.text == "当前任务已停止"


async def test_terminal_failure_uses_only_its_tenants_last_language() -> None:
    client = ReplyLocaleSettings(_LocaleClient("en-US"))
    await client.fetch_snapshot(tenant_id=TENANT)
    client.source = _FailingLocaleClient()
    catalog = MessageCatalog(MESSAGES_FILE)
    for tenant, expected in [(TENANT, "This run has been stopped."), ("new", "当前任务已停止")]:
        result = await _render_message(
            DeliveryMessage(type="terminal", text="", status="CANCELLED"),
            catalog, settings_client=client, tenant_id=tenant,
        )
        assert result.text == expected


async def test_non_empty_or_non_terminal_message_does_not_read_settings() -> None:
    client = _LocaleClient("en-US")
    catalog = MessageCatalog(MESSAGES_FILE)

    text_message = await _render_message(
        DeliveryMessage(type="text", text="already rendered"),
        catalog,
        settings_client=client,
        tenant_id=TENANT,
    )
    terminal_with_text = await _render_message(
        DeliveryMessage(type="terminal", text="already rendered", status="CANCELLED"),
        catalog,
        settings_client=client,
        tenant_id=TENANT,
    )

    assert text_message.text == "already rendered"
    assert terminal_with_text.text == "already rendered"
    assert client.calls == 0

async def test_shared_language_rejects_stale_revision_and_recovers() -> None:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("requires isolated Redis")
    tenant = str(uuid4())

    class Settings(_LocaleClient):
        revision = 1

        async def fetch_snapshot(self, **kwargs: str) -> PlatformSettingsSnapshot:
            return PlatformSettingsSnapshot(
                revision=self.revision, settings={"locale": {"default_locale": self.locale}}
            )

    async with Redis.from_url(url) as redis:
        source = Settings("en-US")
        writer = ReplyLocaleSettings(source, redis)
        reader = ReplyLocaleSettings(_FailingLocaleClient(), redis)
        try:
            await writer.fetch_snapshot(tenant_id=tenant)
            assert await reader.fallback(tenant, "zh-CN") == "en-US"
            assert await reader.fallback(str(uuid4()), "zh-CN") == "zh-CN"
            source.revision, source.locale = 0, "zh-CN"
            await writer.fetch_snapshot(tenant_id=tenant)
            assert await reader.fallback(tenant, "zh-CN") == "en-US"
            source.revision = 2
            await writer.fetch_snapshot(tenant_id=tenant)
            assert await reader.fallback(tenant, "en-US") == "zh-CN"
        finally:
            await redis.delete(writer._key(tenant))
