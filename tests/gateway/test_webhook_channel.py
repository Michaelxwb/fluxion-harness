"""S-07 单元面：通用 Webhook 适配器的验签/时间戳/规范化与配置装配。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from uuid import uuid4

import httpx
import pytest
from fakes import StubConsole
from fastapi import Request, Response
from muad_common import SharedSettings
from muad_contracts import DeliveryMessage, DeliveryRouteInput
from muad_im_gateway.channels.base import ChannelAdapterUnavailable, ChannelRegistry
from muad_im_gateway.channels.registry import build_channel_registry
from muad_im_gateway.channels.webhook import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookAuthError,
    WebhookChannelAdapter,
    WebhookChannelConfig,
    parse_webhook_channels,
)
from pydantic import ValidationError

SECRET = "unit-webhook-secret"
CHANNEL = "WECOM"


def _adapter(**kwargs: object) -> WebhookChannelAdapter:
    return WebhookChannelAdapter(WebhookChannelConfig(channel=CHANNEL, secret=SECRET), **kwargs)


def _body(event_id: str = "6f1c7a1e-2f5b-4c49-9a9a-5f6e3f0a1b2c") -> bytes:
    return json.dumps(
        {
            "event_id": event_id,
            "bot_id": "bot-1",
            "external_user_id": "user-1",
            "external_conversation_id": "conv-1",
            "message_id": "msg-1",
            "text": "hi",
        }
    ).encode()


def _headers(timestamp: int, raw: bytes, *, secret: str = SECRET) -> dict[str, str]:
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256).hexdigest()
    return {TIMESTAMP_HEADER: str(timestamp), SIGNATURE_HEADER: signature}


def test_valid_signature_is_accepted_and_normalized() -> None:
    adapter = _adapter()
    raw = _body()
    adapter.verify(raw_body=raw, headers=_headers(int(time.time()), raw))

    event = adapter.normalize(raw_body=raw, tenant_id="t1")

    assert event.channel == CHANNEL
    assert event.tenant_id == "t1"
    assert event.external_message_id == "msg-1"
    assert str(event.event_id) == "6f1c7a1e-2f5b-4c49-9a9a-5f6e3f0a1b2c"


def test_wrong_signature_is_rejected() -> None:
    adapter = _adapter()
    raw = _body()
    with pytest.raises(WebhookAuthError):
        adapter.verify(raw_body=raw, headers=_headers(int(time.time()), raw, secret="other"))


def test_stale_or_future_timestamp_is_rejected() -> None:
    adapter = _adapter(timestamp_tolerance_sec=300)
    raw = _body()
    for timestamp in (int(time.time()) - 301, int(time.time()) + 301):
        with pytest.raises(WebhookAuthError):
            adapter.verify(raw_body=raw, headers=_headers(timestamp, raw))


def test_missing_or_malformed_headers_are_rejected() -> None:
    adapter = _adapter()
    raw = _body()
    for headers in (
        {},
        {TIMESTAMP_HEADER: "not-a-number", SIGNATURE_HEADER: "x"},
        {TIMESTAMP_HEADER: str(int(time.time()))},
    ):
        with pytest.raises(WebhookAuthError):
            adapter.verify(raw_body=raw, headers=headers)


def test_body_without_event_id_is_rejected() -> None:
    adapter = _adapter()
    raw = json.dumps({"bot_id": "b", "external_user_id": "u", "message_id": "m"}).encode()
    with pytest.raises(ValidationError):
        adapter.normalize(raw_body=raw, tenant_id="t1")


def test_extra_body_fields_are_rejected() -> None:
    adapter = _adapter(timestamp_tolerance_sec=300)
    raw = json.dumps(
        {
            "event_id": "6f1c7a1e-2f5b-4c49-9a9a-5f6e3f0a1b2c",
            "bot_id": "b",
            "external_user_id": "u",
            "message_id": "m",
            "url": "https://example.invalid/secret",
        }
    ).encode()
    with pytest.raises(ValidationError):
        adapter.normalize(raw_body=raw, tenant_id="t1")


def test_registry_adds_webhook_channel_from_configuration_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "GATEWAY_WEBHOOK_CHANNELS",
        json.dumps([{"channel": CHANNEL, "secret": SECRET, "reply_url": None}]),
    )
    registry = build_channel_registry(SharedSettings())

    assert registry.names() == ("WEBCHAT", CHANNEL)
    assert isinstance(registry.get(CHANNEL), WebhookChannelAdapter)


def test_registry_without_webhook_configuration_is_webchat_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_WEBHOOK_CHANNELS", "")
    assert build_channel_registry(SharedSettings()).names() == ("WEBCHAT",)


def test_webhook_channel_config_parsing_rejects_bad_input() -> None:
    for raw in (
        "not-json",
        "{}",
        '[{"channel": "", "secret": "s"}]',
        '[{"channel": "WECOM", "secret": ""}]',
        '[{"channel": "WECOM", "secret": "a"}, {"channel": "WECOM", "secret": "b"}]',
    ):
        with pytest.raises(ValueError):
            parse_webhook_channels(raw)


def _outbound(target: str) -> WebhookChannelAdapter:
    return WebhookChannelAdapter(WebhookChannelConfig(CHANNEL, SECRET, reply_url=target))


def _route(user: str) -> DeliveryRouteInput:
    return DeliveryRouteInput(channel=CHANNEL, bot_id="bot", external_user_id=user)


@pytest.mark.integration
async def test_callback_reuses_connection_without_carrying_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "127.0.0.1")
    server = StubConsole()
    received: list[tuple[int, str, str, bool, bool]] = []

    async def record(request: Request) -> Response:
        assert request.client is not None
        body = await request.json()
        received.append((
            request.client.port, request.url.path, body["external_user_id"],
            "authorization" in request.headers, "cookie" in request.headers,
        ))
        status = 503 if body["external_user_id"] == "d" else 204
        return Response(status_code=status, headers={"Set-Cookie": "echo=value; Path=/"})

    server.handlers.update({"/one": record, "/two": record})
    server.start()
    auth = server.url.replace("://", f"://{uuid4().hex}@")
    first, second = _outbound(auth + "/one"), _outbound(server.url + "/two")
    try:
        await first.start()
        await second.start()
        await first.send(_route("a"), DeliveryMessage(text="first"))
        await first.start()
        await first.send(_route("b"), DeliveryMessage(text="second"))
        await second.send(_route("c"), DeliveryMessage(text="third"))
        with pytest.raises(ChannelAdapterUnavailable, match="503"):
            await second.send(_route("d"), DeliveryMessage(text="reject"))
    finally:
        await first.stop()
        await second.stop()
        server.stop()
    assert received[0][0] == received[1][0]
    assert [r[1:] for r in received] == [
        ("/one", "a", True, False), ("/one", "b", True, False),
        ("/two", "c", False, False), ("/two", "d", False, False),
    ]


async def test_callback_unknown_failure_cancel_and_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[httpx.AsyncClient] = []
    closed: list[httpx.AsyncClient] = []
    entered = asyncio.Event()
    close = httpx.AsyncClient.aclose

    async def post(self: httpx.AsyncClient, url: str, *, json: object) -> httpx.Response:
        calls.append(self)
        if len(calls) == 1:
            raise httpx.ReadError("lost reply")
        if len(calls) == 2:
            return httpx.Response(503)
        entered.set()
        await asyncio.Future[None]()
        raise AssertionError("request was not cancelled")

    async def count(self: httpx.AsyncClient) -> None:
        closed.append(self)
        await close(self)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", count)
    adapter = _outbound("https://receiver.invalid/callback")
    await adapter.start()
    for cause in ("unreachable", "503"):
        with pytest.raises(ChannelAdapterUnavailable, match=cause):
            await adapter.send(_route("a"), DeliveryMessage(text="once"))
    pending = asyncio.create_task(adapter.send(_route("b"), DeliveryMessage(text="cancel")))
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert len(calls) == 3 and len(set(calls)) == 1 and not closed
    await adapter.stop()
    await adapter.stop()
    assert closed == calls[:1] and closed[0].is_closed
    with pytest.raises(ChannelAdapterUnavailable, match="not started"):
        await adapter.send(_route("b"), DeliveryMessage(text="after stop"))


async def test_callback_closed_when_next_adapter_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ChannelRegistry()
    first = _outbound("https://receiver.invalid/callback")
    second = WebhookChannelAdapter(WebhookChannelConfig("NEXT", SECRET))

    async def fail() -> None:
        raise RuntimeError("startup failed")

    monkeypatch.setattr(second, "start", fail)
    registry.register(first)
    registry.register(second)
    with pytest.raises(RuntimeError, match="startup failed"):
        await registry.start_all()
    client = first._client
    assert client and not client.is_closed
    await registry.stop_all()
    assert client.is_closed
    await first.start()
    assert first._client is not client
    await first.stop()
