"""维护循环的 Redis leader + PostgreSQL advisory 锁跨周期降级（TASK-012 / FEAT-11）。

三个不变量循环（DeadlineSweeper、Task reclaim、HumanTimeout）共享同一套协调语义：

- Redis 正常时保持单 leader；
- ``LeaderUnavailable`` 时用会话级 ``pg_try_advisory_lock(hashtextextended(key, 0))``
  选出一个持有者；持有者在生命周期内**持续持有锁与专用连接**，按维护节拍执行有界扫描，
  其余副本每拍只做一次轻量 try-lock，不扫描业务表；
- 持有者每拍探测 Redis，恢复（或 Redis 由别的 leader 持有）即解锁/终止连接并回到 Redis 路径；
- 专用连接来自独立引擎（``NullPool``），与共享业务池分离：每副本每 loop 至多 1 条，
  不持有降级权时不保留连接；解锁失败/取消/异常时 ``invalidate()`` 终止底层会话，
  绝不把带锁连接归还连接池。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any, Final, Literal

import sqlalchemy as sa
from muad_common import SharedSettings
from muad_common.leader_election import (
    LeaderElector,
    LeaderLease,
    leader_lease,
)
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from ..metrics import (
    record_loop_tick,
    record_maintenance_coordination,
    record_maintenance_scan,
    structured_log_fields,
)

logger = get_logger("muad_agent_worker.worker.leader_fallback")

Runner = Literal["redis", "pg_fallback"]
FALLBACK_KEY_PREFIX: Final = "muad:maintenance-fallback"
#: 接入降级协调的三个不变量循环（保留清理/工作区维护仍 leader-only）。
MAINTENANCE_LOOP_NAMES: Final = (
    "worker.scheduler.deadline",
    "worker.maintenance",
    "worker.human_timeouts",
)
#: 独立连接预算：每副本每 loop 至多 1 条维护降级专用连接。
MAINTENANCE_FALLBACK_CONNECTION_BUDGET: Final = len(MAINTENANCE_LOOP_NAMES)

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


def fallback_lock_key(loop_name: str, scope: str = "default") -> str:
    if not _NAME.fullmatch(loop_name or "") or not _NAME.fullmatch(scope or ""):
        raise ValueError("invalid maintenance loop_name/scope")
    return f"{FALLBACK_KEY_PREFIX}:{loop_name}:{scope}"


def build_maintenance_fallback_engine(
    settings: SharedSettings | None = None,
) -> AsyncEngine | None:
    """专用连接预算：独立于业务 engine 的 NullPool 引擎（不持有降级权时不保留连接）。"""
    settings = settings or SharedSettings()
    if not settings.database_url:
        return None
    return create_async_engine(settings.database_url, poolclass=NullPool)


async def _invalidate_connection(conn: AsyncConnection) -> None:
    """终止底层会话释放会话级 advisory lock；失败也不能把带锁连接归还池。"""
    try:
        await conn.invalidate()
    except BaseException:
        logger.warning(
            "maintenance_fallback_invalidate_failed",
            extra=structured_log_fields(reason="INVALIDATE_FAILED"),
        )
    try:
        await conn.close()
    except BaseException:
        logger.warning(
            "maintenance_fallback_close_failed",
            extra=structured_log_fields(reason="CLOSE_FAILED"),
        )


class MaintenanceLeaderLoop:
    """一条维护循环的协调器：Redis leader 优先，不可用时跨周期持有 PG 降级权。"""

    def __init__(
        self,
        *,
        loop_name: str,
        owner: str,
        interval_sec: float,
        leader: LeaderElector | None = None,
        fallback_engine: AsyncEngine | None = None,
        scope: str = "default",
        ttl_ms: int = 30_000,
    ) -> None:
        if interval_sec <= 0:
            raise ValueError("maintenance interval must be positive")
        self._loop_name = loop_name
        self._scope = scope
        self._owner = owner
        self._interval_sec = interval_sec
        self._leader = leader
        self._lock_key = fallback_lock_key(loop_name, scope)
        self._ttl_ms = ttl_ms
        self._fallback_engine = fallback_engine
        self._owns_engine = False
        self._fallback_conn: AsyncConnection | None = None

    def _ensure_engine(self) -> AsyncEngine | None:
        if self._fallback_engine is not None:
            return self._fallback_engine
        engine = build_maintenance_fallback_engine()
        if engine is None:
            return None
        self._fallback_engine = engine
        self._owns_engine = True
        return engine

    async def _dispose_owned_engine(self) -> None:
        engine = self._fallback_engine if self._owns_engine else None
        self._owns_engine = False
        self._fallback_engine = None if engine is not None else self._fallback_engine
        if engine is None:
            return
        try:
            await engine.dispose()
        except Exception as exc:
            logger.warning(
                "maintenance_fallback_dispose_failed",
                extra=structured_log_fields(
                    loop=self._loop_name, error_type=type(exc).__name__
                ),
            )

    async def run_forever(self, work: Callable[[], Awaitable[Any]]) -> None:
        lease = leader_lease(
            self._leader,
            loop_name=self._loop_name,
            scope=self._scope,
            owner=self._owner,
            ttl_ms=self._ttl_ms,
        )
        cancelled = False
        failed = False
        try:
            engine = self._ensure_engine()
            while True:
                runner = await self._choose_runner(lease, engine)
                if runner is not None:
                    record_maintenance_scan(self._loop_name, runner)
                    try:
                        await work()
                    except asyncio.CancelledError:
                        if runner == "pg_fallback":
                            await self._release_fallback(invalidate=True)
                        raise
                    except Exception:
                        # 每个循环的 work 已经记录业务失败日志/指标；降级连接不确定即终止释放锁。
                        if runner == "pg_fallback":
                            await self._release_fallback(invalidate=True)
                else:
                    record_loop_tick(self._loop_name, "ok")
                if runner == "redis":
                    await lease.sleep(self._interval_sec)
                else:
                    await asyncio.sleep(self._interval_sec)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except BaseException:
            failed = True
            raise
        finally:
            try:
                await self._release_fallback(invalidate=cancelled or failed)
            finally:
                try:
                    await lease.release()
                finally:
                    await self._dispose_owned_engine()

    async def _choose_runner(
        self, lease: LeaderLease, engine: AsyncEngine | None
    ) -> Runner | None:
        acquired = await self._redis_ensure(lease)
        if acquired:
            if self._fallback_conn is not None:
                await self._release_fallback()
            return "redis"
        if lease.last_failure != "unavailable":
            # Redis 可达但他人持有/租约丢失：释放可能残留的 PG 降级权，回到单 Redis leader。
            if self._fallback_conn is not None:
                await self._release_fallback()
            return None
        if self._fallback_conn is not None:
            if await self._fallback_alive():
                return "pg_fallback"
            await self._release_fallback(invalidate=True)
        if engine is None:
            record_maintenance_coordination("pg_try", "unavailable")
            return None
        return await self._try_fallback(engine)

    async def _redis_ensure(self, lease: LeaderLease) -> bool:
        acquired = await lease.ensure()
        if acquired:
            outcome = "ok"
        elif lease.last_failure in ("unavailable", "held", "lost"):
            outcome = lease.last_failure
        else:
            outcome = "failed"
        record_maintenance_coordination("redis", outcome)
        return acquired

    async def _fallback_alive(self) -> bool:
        conn = self._fallback_conn
        if conn is None:
            return False
        try:
            result = await conn.execute(sa.text("SELECT 1"))
            result.scalar()
            result.close()
            record_maintenance_coordination("pg_try", "held")
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record_maintenance_coordination("pg_try", "failed")
            logger.warning(
                "maintenance_fallback_connection_lost",
                extra=structured_log_fields(
                    loop=self._loop_name,
                    source="pg_try",
                    outcome="failed",
                    error_type=type(exc).__name__,
                ),
            )
            return False

    async def _try_fallback(self, engine: AsyncEngine) -> Runner | None:
        conn: AsyncConnection | None = None
        try:
            conn = await engine.connect()
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            result = await conn.execute(
                sa.text(
                    "SELECT pg_try_advisory_lock("
                    "hashtextextended(CAST(:key AS text), 0)) AS locked"
                ),
                {"key": self._lock_key},
            )
            locked = bool(result.scalar())
            result.close()
        except asyncio.CancelledError:
            if conn is not None:
                await _invalidate_connection(conn)
            record_maintenance_coordination("pg_try", "failed")
            raise
        except Exception as exc:
            record_maintenance_coordination("pg_try", "failed")
            logger.warning(
                "maintenance_fallback_try_failed",
                extra=structured_log_fields(
                    loop=self._loop_name,
                    source="pg_try",
                    outcome="failed",
                    error_type=type(exc).__name__,
                ),
            )
            if conn is not None:
                await _invalidate_connection(conn)
            return None
        if locked:
            self._fallback_conn = conn
            record_maintenance_coordination("pg_try", "acquired")
            logger.info(
                "maintenance_fallback_acquired",
                extra=structured_log_fields(
                    loop=self._loop_name, source="pg_try", outcome="acquired"
                ),
            )
            return "pg_fallback"
        record_maintenance_coordination("pg_try", "busy")
        await conn.close()
        return None

    async def _release_fallback(self, *, invalidate: bool = False) -> None:
        conn, self._fallback_conn = self._fallback_conn, None
        if conn is None:
            return
        if invalidate:
            record_maintenance_coordination("pg_unlock", "invalidated")
            await _invalidate_connection(conn)
            return
        try:
            result = await conn.execute(
                sa.text(
                    "SELECT pg_advisory_unlock("
                    "hashtextextended(CAST(:key AS text), 0)) AS unlocked"
                ),
                {"key": self._lock_key},
            )
            unlocked = bool(result.scalar())
            result.close()
        except asyncio.CancelledError:
            record_maintenance_coordination("pg_unlock", "failed")
            await _invalidate_connection(conn)
            raise
        except Exception as exc:
            record_maintenance_coordination("pg_unlock", "failed")
            logger.warning(
                "maintenance_fallback_unlock_failed",
                extra=structured_log_fields(
                    loop=self._loop_name,
                    source="pg_unlock",
                    outcome="failed",
                    error_type=type(exc).__name__,
                ),
            )
            await _invalidate_connection(conn)
            return
        if not unlocked:
            record_maintenance_coordination("pg_unlock", "failed")
            logger.warning(
                "maintenance_fallback_unlock_failed",
                extra=structured_log_fields(
                    loop=self._loop_name,
                    source="pg_unlock",
                    outcome="failed",
                    reason="LOCK_NOT_HELD",
                ),
            )
            await _invalidate_connection(conn)
            return
        record_maintenance_coordination("pg_unlock", "ok")
        logger.info(
            "maintenance_fallback_released",
            extra=structured_log_fields(
                loop=self._loop_name, source="pg_unlock", outcome="ok"
            ),
        )
        try:
            await conn.close()
        except Exception:
            await _invalidate_connection(conn)


async def run_maintenance_loop(
    *,
    loop_name: str,
    owner: str,
    interval_sec: float,
    work: Callable[[], Awaitable[Any]],
    leader: LeaderElector | None = None,
    fallback_engine: AsyncEngine | None = None,
    scope: str = "default",
) -> None:
    """三个不变量循环的统一入口：Redis leader 优先，故障时 PG 降级跨周期持有。"""
    loop = MaintenanceLeaderLoop(
        loop_name=loop_name,
        owner=owner,
        interval_sec=interval_sec,
        leader=leader,
        fallback_engine=fallback_engine,
        scope=scope,
    )
    await loop.run_forever(work)


__all__ = [
    "FALLBACK_KEY_PREFIX",
    "MAINTENANCE_FALLBACK_CONNECTION_BUDGET",
    "MAINTENANCE_LOOP_NAMES",
    "MaintenanceLeaderLoop",
    "Runner",
    "build_maintenance_fallback_engine",
    "fallback_lock_key",
    "run_maintenance_loop",
]
