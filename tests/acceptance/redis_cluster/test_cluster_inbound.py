"""S-02: Cluster 模式下 32 个入站 shard 全部可达且只消费一次。

真实边界：真实 Gateway 子进程 + 真实 3 节点 Redis Cluster + 真实 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime

from muad_agent_runtime.infrastructure.model_control_store import ModelControlRedisStore
from muad_common.redis_client import RedisClient
from muad_contracts.im import InboundEvent, inbound_stream_key_for_shard
from redis.asyncio import Redis as PlainRedis
from redis.crc import key_slot

from tests.acceptance.im_gateway.environment import (
    BOT_ID,
    TENANT,
    GatewayStack,
    count_tenant_rows,
    latest_run_id,
    restart_process,
    wait_for_new_run_terminal,
)

INBOUND_GROUP = "im-ingress"
DEAD_STREAM = "muad:im:inbound:dead"
SHARD_COUNT = 32


def _event(stack: GatewayStack, message_id: str) -> InboundEvent:
    return InboundEvent(
        event_id=uuid.uuid4(),
        channel="WECOM",
        tenant_id=TENANT,
        bot_id=BOT_ID,
        external_message_id=message_id,
        external_user_id=stack.bound_external_user_id,
        external_conversation_id=f"{stack.chat_id}-{message_id}",
        text="cluster probe",
        received_at=datetime.now(UTC),
        reply_ref=f"req-{message_id}",
    )


async def _publish_shard(
    client: RedisClient, stack: GatewayStack, prefix: str, shard: int
) -> None:
    await client.xadd(
        inbound_stream_key_for_shard(shard),
        {"event": _event(stack, f"{prefix}-{shard}").model_dump_json()},
        maxlen=5_000,
        approximate=True,
    )


async def _pending(client: RedisClient, shard: int) -> int:
    summary = await client.xpending(inbound_stream_key_for_shard(shard), INBOUND_GROUP)
    if isinstance(summary, dict):
        return int(summary.get("pending") or 0)
    return 0


async def _wait_pending_zero(client: RedisClient, *, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all([await _pending(client, shard) == 0 for shard in range(SHARD_COUNT)]):
            return
        await asyncio.sleep(1.0)
    raise AssertionError("入站 stream 仍有未确认条目（有 shard 未消费完）")


async def _publish_and_wait(
    client: RedisClient, stack: GatewayStack, prefix: str, shard: int
) -> None:
    """逐 shard 投递，并用**本次新建 Run 的终态**做同步点。

    不能一次突发 32 条：同一用户的并发 Run 受准入上限约束（超出即
    RUN_CAPACITY_EXCEEDED），同一路由的并发消息按 E-05 收到 RUN_BUSY——两种情况下
    每次突发都只有一部分事件变成 Run，Run 计数就不再等于「每个 shard 恰好消费一次」。
    本用例验证的是 shard 可达与 exactly-once 消费，逐条投递由真实 Run 终态推进。
    """
    previous = await latest_run_id()
    await _publish_shard(client, stack, prefix, shard)
    await wait_for_new_run_terminal(previous_run_id=previous)


async def test_s02_cluster_inbound(
    cluster_client: RedisClient, gateway_stack: GatewayStack
) -> None:
    stack = gateway_stack
    control = ModelControlRedisStore(cluster_client)
    assert not await control.control_needs_recovery(stack.tenant_id), "预热必须绑定 meta 槽位主节点"
    keys = [inbound_stream_key_for_shard(shard) for shard in range(SHARD_COUNT)]
    assert len({key_slot(key.encode()) for key in keys}) == 1

    before = await count_tenant_rows("runtime.run_record")
    for shard in range(SHARD_COUNT):
        await _publish_and_wait(cluster_client, stack, "s02", shard)
    await _wait_pending_zero(cluster_client)
    assert await count_tenant_rows("runtime.run_record") == before + SHARD_COUNT, (
        "入站事件必须各处理一次（含重复检查）"
    )

    assert all([await _pending(cluster_client, shard) == 0 for shard in range(SHARD_COUNT)])
    assert await cluster_client.xlen(DEAD_STREAM) == 0

    log = stack.processes["gateway"].log_path.read_text(errors="replace")
    assert "MovedError" not in log
    assert "CROSSSLOT" not in log

    # 重启后继续消费同一消费组，pending 归零。
    restart_process(stack.processes["gateway"])
    await _publish_and_wait(cluster_client, stack, "s02-restart", 0)
    await _wait_pending_zero(cluster_client)
    assert await count_tenant_rows("runtime.run_record") == before + SHARD_COUNT + 1

    # RULE-09：pub/sub 走普通连接，发布端与订阅端可以分布在不同节点。
    primaries = cluster_client.get_primaries()
    assert primaries
    subscriber = PlainRedis(
        host=primaries[0].host, port=int(primaries[0].port), decode_responses=True
    )
    pubsub = subscriber.pubsub()
    try:
        await pubsub.subscribe("muad:probe:notify")
        publisher = primaries[1] if len(primaries) > 1 else primaries[0]
        await cluster_client.execute_command(
            "PUBLISH", "muad:probe:notify", "ok", target_nodes=publisher
        )
        received = None
        for _ in range(5):
            message = await pubsub.get_message(timeout=1.0)
            if message and message.get("type") == "message":
                received = message.get("data")
                break
        assert received == "ok"
    finally:
        await pubsub.aclose()
        await subscriber.aclose()

    # 保留窗口：已确认条目在窗口外被裁剪，pending 始终受保护（保持 0）。
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        lengths = [await cluster_client.xlen(key) for key in keys]
        if sum(lengths) == 0:
            break
        await asyncio.sleep(5.0)
    assert sum([await cluster_client.xlen(key) for key in keys]) == 0
    assert all([await _pending(cluster_client, shard) == 0 for shard in range(SHARD_COUNT)])
