import uuid
from typing import Any

import httpx
from httpx import AsyncClient
from muad_console_platform.infrastructure.db import get_session_factory
from sqlalchemy import text

from console_channel.conftest import CHANNEL, ChannelContext
from tests.internal_service import service_headers

RESOLVE_URL = "/internal/channel/resolve"
TARGETS_URL = "/internal/channel/targets"


def _headers(channel: ChannelContext, tenant_id: str | None = None) -> dict[str, str]:
    return service_headers(tenant_id or channel.tenant_id)


def _payload(bot_id: str, external_user_id: str, channel_name: str = CHANNEL) -> dict[str, str]:
    return {
        "channel": channel_name,
        "bot_id": bot_id,
        "external_user_id": external_user_id,
    }


async def _resolve(
    client: AsyncClient,
    channel: ChannelContext,
    *,
    bot_id: str,
    external_user_id: str,
    tenant_id: str | None = None,
) -> dict[str, object]:
    response = await client.post(
        RESOLVE_URL,
        json=_payload(bot_id, external_user_id),
        headers=_headers(channel, tenant_id),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == "0"
    data: dict[str, Any] = body["data"]
    return data


async def _resolve_error(
    client: AsyncClient,
    channel: ChannelContext,
    *,
    bot_id: str,
    external_user_id: str,
) -> httpx.Response:
    return await client.post(
        RESOLVE_URL,
        json=_payload(bot_id, external_user_id),
        headers=_headers(channel),
    )


async def test_resolve_requires_internal_service(
    client: AsyncClient, channel: ChannelContext
) -> None:
    payload = _payload(channel.bot_id, channel.bound_external_user_id)
    for headers in (
        {"X-Tenant-Id": channel.tenant_id},
        {"X-Tenant-Id": channel.tenant_id, "X-Internal-Service": "wrong-token"},
    ):
        response = await client.post(RESOLVE_URL, json=payload, headers=headers)
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"


async def test_unknown_bot_returns_bot_not_found(
    client: AsyncClient, channel: ChannelContext
) -> None:
    response = await _resolve_error(
        client,
        channel,
        bot_id=f"unknown-{uuid.uuid4()}",
        external_user_id=channel.unbound_external_user_id,
    )
    assert response.status_code in (403, 404)
    assert response.json()["code"] == "BOT_NOT_FOUND"


async def test_disabled_bot_returns_bot_not_found(
    client: AsyncClient, channel: ChannelContext
) -> None:
    response = await _resolve_error(
        client,
        channel,
        bot_id=channel.disabled_bot_id,
        external_user_id=channel.unbound_external_user_id,
    )
    assert response.status_code in (403, 404)
    assert response.json()["code"] == "BOT_NOT_FOUND"


async def test_deleted_bot_returns_bot_not_found(
    client: AsyncClient, channel: ChannelContext
) -> None:
    response = await _resolve_error(
        client,
        channel,
        bot_id=channel.deleted_bot_id,
        external_user_id=channel.unbound_external_user_id,
    )
    assert response.status_code in (403, 404)
    assert response.json()["code"] == "BOT_NOT_FOUND"


async def test_known_bot_without_identity_returns_agent(
    client: AsyncClient, channel: ChannelContext
) -> None:
    data = await _resolve(
        client,
        channel,
        bot_id=channel.bot_id,
        external_user_id=channel.unbound_external_user_id,
    )
    assert data == {
        "bound": False,
        "entry_id": str(channel.bot_account_id),
        "agent_id": str(channel.agent_id),
        "platform_user_id": None,
        "authorized": False,
    }


async def test_bound_without_grant_is_unauthorized(
    client: AsyncClient, channel: ChannelContext
) -> None:
    data = await _resolve(
        client,
        channel,
        bot_id=channel.bot_id,
        external_user_id=channel.ungranted_external_user_id,
    )
    assert data == {
        "bound": True,
        "entry_id": str(channel.bot_account_id),
        "agent_id": str(channel.agent_id),
        "platform_user_id": str(channel.ungranted_user_id),
        "authorized": False,
    }


async def test_bound_with_grant_is_authorized(
    client: AsyncClient, channel: ChannelContext
) -> None:
    data = await _resolve(
        client,
        channel,
        bot_id=channel.bot_id,
        external_user_id=channel.bound_external_user_id,
    )
    assert data == {
        "bound": True,
        "entry_id": str(channel.bot_account_id),
        "agent_id": str(channel.agent_id),
        "platform_user_id": str(channel.actor_user_id),
        "authorized": True,
    }


async def test_disabled_platform_user_is_unauthorized(
    client: AsyncClient, channel: ChannelContext
) -> None:
    data = await _resolve(
        client,
        channel,
        bot_id=channel.bot_id,
        external_user_id=channel.disabled_external_user_id,
    )
    assert data == {
        "bound": True,
        "entry_id": str(channel.bot_account_id),
        "agent_id": str(channel.agent_id),
        "platform_user_id": str(channel.disabled_user_id),
        "authorized": False,
    }


async def test_disabled_agent_is_unauthorized(
    client: AsyncClient, channel: ChannelContext
) -> None:
    before = await _resolve(
        client,
        channel,
        bot_id=channel.bot_id,
        external_user_id=channel.bound_external_user_id,
    )
    assert before["authorized"] is True

    async with get_session_factory()() as session:
        await session.execute(
            text("UPDATE control.agent_definition SET enabled = false WHERE id = :agent_id"),
            {"agent_id": channel.agent_id},
        )
        await session.commit()

    data = await _resolve(
        client,
        channel,
        bot_id=channel.bot_id,
        external_user_id=channel.bound_external_user_id,
    )
    assert data == {
        "bound": True,
        "entry_id": str(channel.bot_account_id),
        "agent_id": str(channel.agent_id),
        "platform_user_id": str(channel.actor_user_id),
        "authorized": False,
    }

    # grant 仍然有效，authorized=False 只来自 Agent enabled 判定
    async with get_session_factory()() as session:
        active_grants = await session.scalar(
            text(
                "SELECT count(*) FROM control.agent_access_grant "
                "WHERE user_id = :user_id AND agent_id = :agent_id AND is_deleted = false"
            ),
            {"user_id": channel.actor_user_id, "agent_id": channel.agent_id},
        )
    assert active_grants == 1


async def test_tenant_isolation_hides_other_tenant_bot(
    client: AsyncClient, channel: ChannelContext
) -> None:
    """跨租户 bot 在本租户视角等同未配置：BOT_NOT_FOUND，不泄露其存在性。"""
    response = await client.post(
        RESOLVE_URL,
        json=_payload(channel.bot_id, channel.bound_external_user_id),
        headers=_headers(channel, channel.other_tenant_id),
    )
    assert response.status_code in (403, 404)
    assert response.json()["code"] == "BOT_NOT_FOUND"


async def test_targets_returns_bound_outbound_identities(
    client: AsyncClient, channel: ChannelContext
) -> None:
    response = await client.get(
        TARGETS_URL,
        params={
            "platform_user_id": str(channel.actor_user_id),
            "agent_id": str(channel.agent_id),
        },
        headers=service_headers(channel.tenant_id),
    )
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert len(items) == 1
    item = items[0]
    assert item["channel"] == CHANNEL
    assert item["bot_id"] == channel.bot_id
    assert item["external_user_id"] == channel.bound_external_user_id
    assert item["external_conversation_id"] is None
    assert item["agent_id"] == str(channel.agent_id)


async def test_targets_are_scoped_to_each_platform_user(
    client: AsyncClient, channel: ChannelContext
) -> None:
    cases = (
        (channel.actor_user_id, channel.bound_external_user_id),
        (channel.ungranted_user_id, channel.ungranted_external_user_id),
    )
    for user_id, expected_external in cases:
        response = await client.get(
            TARGETS_URL,
            params={
                "platform_user_id": str(user_id),
                "agent_id": str(channel.agent_id),
            },
            headers=service_headers(channel.tenant_id),
        )
        assert response.status_code == 200, response.text
        items = response.json()["data"]["items"]
        assert [item["external_user_id"] for item in items] == [expected_external]


async def test_targets_are_scoped_to_the_deployment_tenant(
    client: AsyncClient, channel: ChannelContext
) -> None:
    response = await client.get(
        TARGETS_URL,
        params={"platform_user_id": str(channel.actor_user_id)},
        headers=service_headers(channel.other_tenant_id),
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["items"] == []
