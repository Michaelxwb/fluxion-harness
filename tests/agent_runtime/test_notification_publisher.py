"""通知实时发布器：提交后 best-effort 发布，失败不上抛。"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from muad_agent_runtime.infrastructure.notification_publisher import (
    NOTIFICATION_CHANNEL,
    NotificationPublisher,
    NullNotificationPublisher,
)
from redis.exceptions import RedisError


class FakeRedis:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[tuple[str, str]] = []
        self.values: dict[str, str] = {}
        self.closed = False
        self.calls: list[str] = []

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        assert numkeys == 1
        key, value, ttl, channel, payload = args
        self.calls.append("eval")
        if self.fail:
            raise RedisError("redis down")
        assert "SET" in script and script.index("SET") < script.index("PUBLISH")
        assert int(ttl) > 0
        self.values[key] = str(value)
        self.published.append((channel, payload))
        return 1

    async def publish(self, channel: str, body: str) -> int:
        self.calls.append("publish")
        if self.fail:
            raise RedisError("redis down")
        self.published.append((channel, body))
        return 1

    async def aclose(self) -> None:
        self.closed = True


async def test_publish_emits_lightweight_event() -> None:
    client = FakeRedis()
    publisher = NotificationPublisher(client)  # type: ignore[arg-type]
    notification_id = uuid.uuid4()
    user_id = uuid.uuid4()
    notification = {"id": str(notification_id), "seq": 7}
    await publisher.publish(
        tenant_id="t1",
        user_id=user_id,
        notification_id=notification_id,
        seq=7,
        notification=notification,
    )
    channel, payload = client.published[0]
    assert channel == NOTIFICATION_CHANNEL
    body = json.loads(payload)
    assert body["tenant_id"] == "t1"
    assert body["user_id"] == str(user_id)
    assert body["notification_id"] == str(notification_id)
    assert body["seq"] == 7
    assert body["notification"] == notification
    assert client.values[f"muad:webchat:notify:seq:t1:{user_id}"] == "7"
    assert client.calls == ["eval"]


async def test_publish_failure_is_visible_but_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    publisher = NotificationPublisher(FakeRedis(fail=True))  # type: ignore[arg-type]
    await publisher.publish(
        tenant_id="t1",
        user_id=uuid.uuid4(),
        notification_id=uuid.uuid4(),
        seq=1,
        notification={"id": "n"},
    )
    assert "webchat_notification_publish_failed" in caplog.text
    await publisher.aclose()


async def test_null_publisher_is_noop() -> None:
    publisher = NullNotificationPublisher()
    await publisher.publish(
        tenant_id="t1",
        user_id=uuid.uuid4(),
        notification_id=uuid.uuid4(),
        seq=1,
        notification={"id": "n"},
    )
    await publisher.aclose()


async def test_failed_last_emit_retries_merged_control_only_then_stops() -> None:
    client = FakeRedis(fail=True)
    publisher = NotificationPublisher(client)  # type: ignore[arg-type]
    user = uuid.uuid4()
    try:
        await publisher.publish(
            tenant_id="t1", user_id=user, notification_id=uuid.uuid4(), seq=4,
            notification={"summary": "never replay"},
        )
        async with asyncio.timeout(2):
            while "publish" not in client.calls:
                await asyncio.sleep(0.001)
            publisher.invalidate("t1", user)
            client.fail = False
            while not client.published:
                await asyncio.sleep(0.001)
        assert [json.loads(body) for _, body in client.published] == [{"invalidate": [["t1", str(user)]]}]
        assert client.calls.count("eval") == 1 and client.values == {}
    finally:
        await publisher.aclose()
    assert client.closed


async def test_pending_overflow_broadens_only_one_tenant_and_restart_sends_no_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.infrastructure import notification_publisher

    monkeypatch.setattr(notification_publisher, "_MAX_PENDING", 3)
    client = FakeRedis()
    publisher = NotificationPublisher(client)  # type: ignore[arg-type]
    try:
        for _ in range(5):
            publisher.invalidate("t1", uuid.uuid4())
        async with asyncio.timeout(1):
            while not client.published:
                await asyncio.sleep(0)
            assert json.loads(client.published[0][1]) == {"invalidate": [["t1", None]]}
            publisher.recover()
            while len(client.published) < 2:
                await asyncio.sleep(0)
        assert json.loads(client.published[1][1]) == {"restart": True}
        assert client.values == {}
    finally:
        await publisher.aclose()


async def test_post_commit_timeout_only_invalidates_notifications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import run_service
    from muad_agent_runtime.infrastructure import notification_publisher
    from muad_agent_runtime.infrastructure.models.runtime import RunRecord

    monkeypatch.setattr(run_service, "_POST_COMMIT_NOTICE_BUDGET_SEC", 0.01)
    client = FakeRedis()
    publisher = NotificationPublisher(client)  # type: ignore[arg-type]
    monkeypatch.setattr(notification_publisher, "_publisher", publisher)
    service = object.__new__(run_service.RunService)
    run = RunRecord(id=uuid.uuid4(), tenant_id="t1", user_id=uuid.uuid4())
    try:
        for stage in ("wake", "notification"):
            await service._bounded_post_commit(run, stage, asyncio.sleep(1))
        async with asyncio.timeout(1):
            while not client.published:
                await asyncio.sleep(0)
        assert client.calls == ["publish"]
        assert json.loads(client.published[0][1]) == {"invalidate": [["t1", str(run.user_id)]]}
    finally:
        await publisher.aclose()
