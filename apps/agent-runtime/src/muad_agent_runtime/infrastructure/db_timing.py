"""数据库连接等待/持有的分段计时（容量瓶颈定位；不改变连接语义）。

两段样本分别回答两个问题：

- **取连接的等待**：每次 Pool.connect 调用独立计时，含排队、建连、探活和内部重试。
- **持有时间**：成功取得连接到归还或分离的墙钟。持有时间远大于语句时间的部分就是
  "连接在手但没在跑 SQL"（idle-in-transaction 的应用侧对应物）；PG 侧另由
  `pg_stat_activity` 采样对账。

label 只有闭集，不含连接/事务/资源 ID。
"""

from __future__ import annotations

import asyncio
import time

from muad_logging import get_logger
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry, PoolProxiedConnection

from ..metrics import (
    DB_COMMIT_SECONDS,
    DB_CONNECTION_HOLD_SECONDS,
    DB_POOL_CHECKOUT_SECONDS,
    DB_POOL_CHECKOUT_TOTAL,
    record_counter,
    record_latency,
)

logger = get_logger(__name__)
_CHECKOUT_STARTED_KEY = "muad_checkout_started"
_COMMIT_STARTED_KEY = "muad_commit_started"
_SESSION_TIMING_INSTALLED = False


class TimedAsyncAdaptedQueuePool(AsyncAdaptedQueuePool):
    """Count each caller once, outside QueuePool's recursive _do_get retries."""

    def connect(self) -> PoolProxiedConnection:
        started = time.monotonic()
        status = "failed"
        try:
            connection = super().connect()
            # record_info survives invalidation and is never shared between pool entries.
            info = connection.record_info
            if info is not None:
                info[_CHECKOUT_STARTED_KEY] = time.monotonic()
            status = "ok"
            return connection
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except (PoolTimeout, TimeoutError):
            status = "timeout"
            raise
        finally:
            _record_timing(DB_POOL_CHECKOUT_SECONDS, started, status)


def _record_timing(name: str, started: float, status: str | None = None) -> None:
    try:
        record_latency(name, time.monotonic() - started)
        if status is not None:
            record_counter(DB_POOL_CHECKOUT_TOTAL, labels={"status": status})
    except Exception as exc:  # noqa: BLE001 - instrumentation must not interrupt pool operations
        logger.warning("db_timing_failed metric=%s error=%s", name, type(exc).__name__)


def _on_checkin(dbapi_connection: object, connection_record: ConnectionPoolEntry) -> None:
    info = connection_record.record_info
    started = info.pop(_CHECKOUT_STARTED_KEY, None) if info is not None else None
    if started is not None:
        _record_timing(DB_CONNECTION_HOLD_SECONDS, started)


def _on_before_commit(session: Session) -> None:
    session.info[_COMMIT_STARTED_KEY] = time.monotonic()


def _on_after_commit(session: Session) -> None:
    started = session.info.pop(_COMMIT_STARTED_KEY, None)
    if started is not None:
        _record_timing(DB_COMMIT_SECONDS, started)


def _install_session_timing() -> None:
    """全局 Session 事件只挂一次：commit 墙钟（含 flush）单独成族。"""
    global _SESSION_TIMING_INSTALLED
    if _SESSION_TIMING_INSTALLED:
        return
    event.listen(Session, "before_commit", _on_before_commit)
    event.listen(Session, "after_commit", _on_after_commit)
    _SESSION_TIMING_INSTALLED = True


def install_db_timing(engine: AsyncEngine) -> None:
    """把持有时间监听器挂到真实连接池上（每引擎一次；重复挂会重复计数）。"""
    pool = engine.sync_engine.pool
    event.listen(pool, "checkin", _on_checkin)
    event.listen(pool, "detach", _on_checkin)
    _install_session_timing()
