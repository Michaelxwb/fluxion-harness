import uuid
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from muad_console_platform.application.channel_service import ChannelService
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.channel import ChannelIdentity
from muad_console_platform.infrastructure.models.control import (
    AgentAccessGrant,
    AgentDefinition,
    PlatformUser,
)
from muad_contracts import ChannelResolveRequest
from sqlalchemy import Update, event, text, update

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


def _resolution_changes(channel: ChannelContext) -> dict[str, Update]:
    identity = update(ChannelIdentity).where(
        ChannelIdentity.bot_account_id == channel.bot_account_id,
        ChannelIdentity.external_user_id == channel.bound_external_user_id,
    )
    user = update(PlatformUser).where(PlatformUser.id == channel.actor_user_id)
    agent = update(AgentDefinition).where(AgentDefinition.id == channel.agent_id)
    grant = update(AgentAccessGrant).where(
        AgentAccessGrant.agent_id == channel.agent_id,
        AgentAccessGrant.user_id == channel.actor_user_id,
    )
    return {
        "deleted_identity": identity.values(is_deleted=True),
        "foreign_identity": identity.values(tenant_id=channel.other_tenant_id),
        "other_channel": identity.values(channel="MSSWWEB"),
        "deleted_user": user.values(is_deleted=True),
        "disabled_user": user.values(status="DISABLED"),
        "foreign_user": user.values(tenant_id=channel.other_tenant_id),
        "deleted_agent": agent.values(is_deleted=True),
        "foreign_agent": agent.values(tenant_id=channel.other_tenant_id),
        "revoked_grant": grant.values(is_deleted=True),
        "other_user_grant": grant.values(user_id=channel.ungranted_user_id),
    }


@pytest.mark.parametrize(
    ("change", "bound", "authorized"),
    [
        (None, True, True),
        ("deleted_identity", False, False),
        ("foreign_identity", False, False),
        ("other_channel", False, False),
        ("deleted_user", True, False),
        ("disabled_user", True, False),
        ("foreign_user", True, False),
        ("deleted_agent", True, False),
        ("foreign_agent", True, False),
        ("revoked_grant", True, False),
        ("other_user_grant", True, False),
    ],
)
async def test_resolve_reads_current_binding_and_authorization_in_one_select(
    channel: ChannelContext, change: str | None, bound: bool, authorized: bool
) -> None:
    statements: list[str] = []

    def capture(conn: object, cursor: object, statement: str, *args: object) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    payload = ChannelResolveRequest(channel=CHANNEL, bot_id=channel.bot_id,
                                    external_user_id=channel.bound_external_user_id)
    async with get_session_factory()() as session:
        service = ChannelService(session)
        if change is not None:
            assert (await service.resolve(channel.tenant_id, payload)).authorized
            await session.execute(_resolution_changes(channel)[change])
        connection = (await session.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", capture)
        try:
            result = await service.resolve(channel.tenant_id, payload)
        finally:
            event.remove(connection, "before_cursor_execute", capture)
    assert len(statements) == 1
    assert "bot_account.secret" not in statements[0]
    assert "bot_account.is_deleted = false" in statements[0]  # uq_bot_account_bot_id
    assert result.entry_id == channel.bot_account_id
    assert result.agent_id == channel.agent_id
    assert result.bound is bound
    assert result.platform_user_id == (channel.actor_user_id if bound else None)
    assert result.authorized is authorized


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
