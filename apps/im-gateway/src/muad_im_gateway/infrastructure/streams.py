"""出站命令 Stream（API-06）与投递结果等待。

投递 facade 的诚实边界（design §3.4.1 API-04）：

- **先入队、再有界等待结果**：命令进 `muad:im.outbound:{tenant}:{bot}` 之后才等 Connector 写
  `muad:im:outbound:result:{command_id}`；超时保留 UNKNOWN，迟到确认只能核实原尝试；
- 结果键里带 `route_key`（Connector 侧适配器产出）：网关写交付审计时不需要认识渠道私有形状；
- Redis 故障显式失败（不能持久化就没有"先持久化再 ACK"这回事）。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Mapping
from typing import Any, cast
from uuid import UUID

import redis.asyncio
from muad_contracts.im import (
    DeliveryCommand,
    command_result_key,
    delivery_receipt_key,
    outbound_stream_key,
)
from muad_im_core.streams import stream_text
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import RedisClusterException, ResponseError

RESULT_POLL_SEC = 0.1


class DeliveryStreamsError(Exception):
    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


class DeliveryStreams:
    def __init__(
        self, client: redis.asyncio.Redis | RedisCluster, *, retention_sec: int = 3_600
    ) -> None:
        if retention_sec < 1:
            raise ValueError("stream retention must be positive")
        self._client = client
        self._retention_ms = retention_sec * 1000

    async def enqueue(self, command: DeliveryCommand) -> str:
        """XADD 一条出站命令；返回 entry id（可观测/排障用）。"""
        stream = outbound_stream_key(command)
        try:
            entry_id = await self._client.xadd(
                stream,
                {
                    "command_id": str(command.command_id),
                    "channel": command.channel,
                    "tenant_id": command.tenant_id,
                    "bot_id": command.bot_id,
                    "event": command.model_dump_json(),
                },
                # 时间窗口必须精确裁剪：近似裁剪在小流量流上永不触发，旧条目会一直留着。
                minid=f"{int(time.time() * 1000) - self._retention_ms}-0",
                approximate=False,
            )
        except ResponseError as exc:
            raise DeliveryStreamsError(f"enqueue failed: {exc}") from exc
        except redis.exceptions.TimeoutError as exc:
            # The command may have reached Redis before the acknowledgement timed out.
            raise DeliveryStreamsError(f"enqueue failed: {exc}", uncertain=True) from exc
        except (redis.RedisError, OSError) as exc:
            raise DeliveryStreamsError(f"enqueue failed: {exc}") from exc
        return str(entry_id)

    async def await_result(self, command_id: UUID, *, timeout_sec: float) -> dict[str, Any] | None:
        """有界等待 Connector 的结果；超时返回 `None`。"""
        deadline = time.monotonic() + timeout_sec
        key = command_result_key(command_id)
        while True:
            try:
                raw = await self._client.get(key)
            except (redis.RedisError, OSError) as exc:
                raise DeliveryStreamsError(f"result read failed: {exc}") from exc
            if raw is not None:
                return _parse_result(raw)
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(RESULT_POLL_SEC)

    async def delivery_receipt(
        self, tenant_id: str, delivery_key: str, target_key: str,
    ) -> dict[str, str]:
        key = delivery_receipt_key(tenant_id, delivery_key, target_key)
        try:
            raw = await cast(Awaitable[Mapping[object, object]], self._client.hgetall(key))
            return {stream_text(k): stream_text(v) for k, v in raw.items()}
        except (redis.RedisError, RedisClusterException, OSError, UnicodeError) as exc:
            raise DeliveryStreamsError("connector receipt read failed") from exc

    async def aclose(self) -> None:
        await self._client.aclose()

    async def ping(self) -> bool:
        """就绪探针用：声明了依赖 Redis 的通道面时，Redis 不可用即不就绪。"""
        try:
            return bool(await self._client.ping())
        except (redis.RedisError, OSError):
            return False


def _parse_result(raw: object) -> dict[str, Any]:
    text = raw.decode() if isinstance(raw, bytes) else str(raw)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise DeliveryStreamsError("connector result is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise DeliveryStreamsError("connector result must be an object")
    return payload
