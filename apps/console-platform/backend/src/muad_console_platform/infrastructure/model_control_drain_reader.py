"""Console model-control Redis drain reader (TASK-009).

排空判定读取 Redis live 索引（credential/group），同时校验同 slot 的 `meta`：
schema=v1、`server_run_id` 与脚本内 `INFO server run_id` 一致、`control_state=READY`。
Redis 不可用/缺失/恢复中显式 fail-closed（`ModelControlDrainUnavailable`），绝不返回 false。
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

from muad_common import SharedSettings
from muad_common.redis_client import (
    RedisCache,
    close_redis_cache,
    create_redis_client,
    redis_cache_key,
    split_cluster_seeds,
)
from muad_contracts.model_control import (
    live_cred_key,
    live_group_key,
    meta_key,
    validate_script_keys,
)
from redis.exceptions import RedisClusterException, RedisError

# 只读脚本：显式 KEYS；未加载脚本时客户端回退 EVAL。
_DRAIN_LUA = r"""
local meta = redis.call('HMGET', KEYS[1], 'schema', 'server_run_id', 'control_state')
if meta[1] ~= 'v1' then return 'UNAVAILABLE' end
local info = redis.call('INFO', 'server')
local run_id = string.match(info, 'run_id:([0-9a-f]+)') or ''
if (not meta[2]) or meta[2] ~= run_id or meta[3] ~= 'READY' then
  return 'UNAVAILABLE'
end
return redis.call('SCARD', KEYS[2])
"""
_DRAIN_SHA = hashlib.sha1(_DRAIN_LUA.encode("utf-8")).hexdigest()


class ModelControlDrainUnavailable(RuntimeError):
    """Redis 不可用/控制态缺失或恢复中：Console 排空判定 fail-closed。"""


class ModelControlDrainReader:
    def __init__(self, client: Any | None) -> None:
        self._client = client

    async def has_live_for_credential(self, tenant_id: str, credential_id: UUID) -> bool:
        keys = validate_script_keys(
            (meta_key(tenant_id), live_cred_key(tenant_id, credential_id)),
            tenant_id=tenant_id,
        )
        return await self._has_live(keys)

    async def has_live_for_group(self, tenant_id: str, quota_group_id: UUID) -> bool:
        keys = validate_script_keys(
            (meta_key(tenant_id), live_group_key(tenant_id, quota_group_id)),
            tenant_id=tenant_id,
        )
        return await self._has_live(keys)

    async def _has_live(self, keys: tuple[str, ...]) -> bool:
        if self._client is None:
            raise ModelControlDrainUnavailable("redis_not_configured")
        client = self._client
        try:
            result = await client.execute_command(
                "EVALSHA", _DRAIN_SHA, len(keys), *keys
            )
        except RedisError as exc:
            if type(exc).__name__ != "NoScriptError":
                raise ModelControlDrainUnavailable(type(exc).__name__) from exc
            try:
                result = await client.execute_command(
                    "EVAL", _DRAIN_LUA, len(keys), *keys
                )
            except (RedisError, RedisClusterException, OSError) as inner:
                raise ModelControlDrainUnavailable(type(inner).__name__) from inner
        except (RedisClusterException, OSError) as exc:
            raise ModelControlDrainUnavailable(type(exc).__name__) from exc
        if isinstance(result, bytes):
            result = result.decode("utf-8")
        if isinstance(result, str):
            if result == "UNAVAILABLE":
                raise ModelControlDrainUnavailable("control_unavailable")
            raise ModelControlDrainUnavailable("invalid_script_reply")
        if isinstance(result, bool) or not isinstance(result, int):
            raise ModelControlDrainUnavailable("invalid_script_reply")
        return int(result) > 0


_DEFAULT_READERS: RedisCache[ModelControlDrainReader] = {}


async def close_drain_readers() -> None:
    await close_redis_cache(_DEFAULT_READERS)


def get_default_drain_reader() -> ModelControlDrainReader:
    """进程级共享 Redis 客户端（按当前事件循环/配置区分，避免每请求新建连接池）。"""
    settings = SharedSettings()
    if not settings.redis_url:
        return ModelControlDrainReader(None)
    seeds = settings.redis_cluster_seeds or ""
    key = redis_cache_key(settings.redis_url, settings.redis_mode, seeds)
    cached = _DEFAULT_READERS.get(key)
    if cached is not None:
        return cached[0]
    client = create_redis_client(
        settings.redis_url, mode=settings.redis_mode, seeds=split_cluster_seeds(seeds),
        decode_responses=True,
    )
    reader = ModelControlDrainReader(client)
    _DEFAULT_READERS[key] = reader, client
    return reader


__all__ = [
    "ModelControlDrainReader",
    "ModelControlDrainUnavailable",
    "get_default_drain_reader",
    "close_drain_readers",
]
