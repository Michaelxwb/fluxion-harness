"""Shared Redis compare-owner leader elector for Runtime/Worker maintenance loops.

纯维护/清理循环用 ``loop_name`` + ``scope`` 的租约 key 保证同一时刻只有一个实例执行；
工作领取/投递/追尾不走这里（它们继续多 Pod 竞争 + 轻量 wake hint + PG 慢兜底）。
Lua 脚本与 TASK-006 leader 原语同一 compare-owner 语义；Redis 不可用时显式抛出
``LeaderUnavailable``，由调用方跳过本轮并告警（fail-closed，不是默认放行）。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from muad_logging import get_logger
from redis.exceptions import RedisClusterException, RedisError

from .redis_client import create_redis_client

LEADER_KEY_PREFIX = "muad:leader:"
logger = get_logger(__name__)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

_ACQUIRE_LUA = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then
  return 1
end
return 0
"""
_RENEW_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
return 0
"""
_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
"""


class LeaderUnavailable(RuntimeError):
    """Redis 不可用/协议错误：leader 维护循环必须跳过并告警。"""


LeaderFailure = Literal["unavailable", "held", "lost"]


class LeaderElector(Protocol):
    async def acquire(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool: ...

    async def renew(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool: ...

    async def release(self, *, loop_name: str, scope: str, owner: str) -> bool: ...

    async def aclose(self) -> None: ...


def _key(loop_name: str, scope: str) -> str:
    if not _NAME.fullmatch(loop_name or "") or not _NAME.fullmatch(scope or ""):
        raise ValueError("invalid leader loop_name/scope")
    return f"{LEADER_KEY_PREFIX}{loop_name}:{scope}"


def _owner(owner: str) -> str:
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 128:
        raise ValueError("invalid leader owner")
    return owner


class NullLeaderElector:
    """无 Redis 的单进程装配：视为唯一实例，保持既有单机行为。"""

    async def acquire(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool:
        _key(loop_name, scope)
        _owner(owner)
        if ttl_ms <= 0:
            raise ValueError("leader ttl must be positive")
        return True

    async def renew(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool:
        _key(loop_name, scope)
        _owner(owner)
        return ttl_ms > 0

    async def release(self, *, loop_name: str, scope: str, owner: str) -> bool:
        _key(loop_name, scope)
        _owner(owner)
        return True

    async def aclose(self) -> None:
        return None


class RedisLeaderElector:
    """Compare-owner Lua leader over the shared Redis (standalone/cluster)."""

    def __init__(
        self,
        redis_url: str,
        *,
        mode: str = "standalone",
        seeds: Sequence[str] | None = None,
        max_connections: int = 16,
    ) -> None:
        self._client = create_redis_client(
            redis_url,
            mode=mode,
            seeds=seeds,
            decode_responses=True,
            max_connections=max_connections,
        )

    async def _eval(self, script: str, key: str, *argv: str) -> bool:
        try:
            result = await cast(Any, self._client.eval(script, 1, key, *argv))
        except (RedisError, RedisClusterException, OSError) as exc:
            raise LeaderUnavailable(type(exc).__name__) from exc
        return bool(int(result))

    async def acquire(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool:
        key = _key(loop_name, scope)
        if ttl_ms <= 0:
            raise ValueError("leader ttl must be positive")
        return await self._eval(_ACQUIRE_LUA, key, _owner(owner), str(int(ttl_ms)))

    async def renew(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool:
        key = _key(loop_name, scope)
        if ttl_ms <= 0:
            raise ValueError("leader ttl must be positive")
        return await self._eval(_RENEW_LUA, key, _owner(owner), str(int(ttl_ms)))

    async def release(self, *, loop_name: str, scope: str, owner: str) -> bool:
        key = _key(loop_name, scope)
        return await self._eval(_RELEASE_LUA, key, _owner(owner))

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if close is not None:
            await close()


def build_leader_elector(
    redis_url: str | None,
    *,
    mode: str = "standalone",
    seeds: Sequence[str] | None = None,
    max_connections: int = 16,
) -> LeaderElector:
    if not redis_url:
        return NullLeaderElector()
    return RedisLeaderElector(
        redis_url, mode=mode, seeds=seeds, max_connections=max_connections
    )


def default_owner() -> str:
    return f"leader:{uuid.uuid4().hex}"


__all__ = [
    "LEADER_KEY_PREFIX",
    "LeaderElector",
    "LeaderFailure",
    "LeaderLease",
    "LeaderUnavailable",
    "NullLeaderElector",
    "RedisLeaderElector",
    "build_leader_elector",
    "default_owner",
    "leader_lease",
    "run_leader_only",
]


@dataclass(slots=True)
class LeaderLease:
    """单次循环 tick 的 leader 持有句柄；作为 async context manager 使用。"""

    elector: LeaderElector
    loop_name: str
    scope: str
    owner: str
    ttl_ms: int = 30_000
    _held: bool = False
    #: 最近一次失败原因：区分 Redis 不可用与他人持有/失去租约（降级路径据此决策）。
    last_failure: LeaderFailure | None = None

    @property
    def held(self) -> bool:
        return self._held

    async def acquire(self) -> bool:
        if self._held:
            return True
        try:
            acquired = await self.elector.acquire(
                loop_name=self.loop_name,
                scope=self.scope,
                owner=self.owner,
                ttl_ms=self.ttl_ms,
            )
        except LeaderUnavailable as exc:
            self.last_failure = "unavailable"
            logger.warning(
                "maintenance_leader_unavailable",
                extra={"loop": self.loop_name, "error_type": type(exc).__name__},
            )
            return False
        if not acquired:
            self.last_failure = "held"
            logger.debug(
                "maintenance_leader_skipped",
                extra={"loop": self.loop_name, "scope": self.scope},
            )
            return False
        self.last_failure = None
        self._held = True
        return True

    async def __aenter__(self) -> bool:
        return await self.acquire()

    async def ensure(self) -> bool:
        """连续周期维护的租约复核：未持有则申请，持有则续租；失败返回 False。"""
        if not self._held and not await self.acquire():
            return False
        return await self.confirm()

    async def sleep(self, interval_sec: float) -> bool:
        """休眠期间按 TTL 分片续租，避免持有者睡眠时租约过期；返回是否仍持有。"""
        if interval_sec <= 0:
            return self._held
        if not self._held:
            await asyncio.sleep(interval_sec)
            return False
        chunk = max(0.05, self.ttl_ms / 1000.0 / 2)
        remaining = interval_sec
        while remaining > 0:
            step = min(remaining, chunk)
            await asyncio.sleep(step)
            remaining -= step
            if not await self.confirm():
                return False
        return True

    async def confirm(self) -> bool:
        if not self._held:
            return False
        try:
            renewed = await self.elector.renew(
                loop_name=self.loop_name,
                scope=self.scope,
                owner=self.owner,
                ttl_ms=self.ttl_ms,
            )
        except LeaderUnavailable as exc:
            self.last_failure = "unavailable"
            logger.warning(
                "maintenance_leader_unavailable",
                extra={"loop": self.loop_name, "error_type": type(exc).__name__},
            )
            return False
        if not renewed:
            self.last_failure = "lost"
            logger.warning(
                "maintenance_leader_lost",
                extra={"loop": self.loop_name, "scope": self.scope},
            )
            self._held = False
        else:
            self.last_failure = None
        return renewed

    async def release(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            await self.elector.release(
                loop_name=self.loop_name,
                scope=self.scope,
                owner=self.owner,
            )
        except LeaderUnavailable:
            self.last_failure = "unavailable"
            logger.warning(
                "maintenance_leader_release_failed",
                extra={"loop": self.loop_name},
            )

    async def __aexit__(self, *args: object) -> None:
        await self.release()


def leader_lease(
    elector: LeaderElector | None,
    *,
    loop_name: str,
    scope: str = "default",
    owner: str,
    ttl_ms: int = 30_000,
) -> LeaderLease:
    return LeaderLease(
        elector or NullLeaderElector(),
        loop_name=loop_name,
        scope=scope,
        owner=owner,
        ttl_ms=ttl_ms,
    )


async def run_leader_only(
    elector: LeaderElector | None,
    *,
    loop_name: str,
    scope: str = "default",
    owner: str,
    ttl_ms: int = 30_000,
    work: Callable[[], Awaitable[Any]],
) -> tuple[Literal["ok", "failed", "skipped"], Any]:
    """Run one leader-only tick: acquire→confirm→work→release; skip on loss/unavailable."""
    lease = leader_lease(
        elector, loop_name=loop_name, scope=scope, owner=owner, ttl_ms=ttl_ms
    )
    async with lease as acquired:
        if not acquired:
            return "skipped", None
        if not await lease.confirm():
            return "skipped", None
        try:
            return "ok", await work()
        except asyncio.CancelledError:
            raise
        except Exception:
            return "failed", None
