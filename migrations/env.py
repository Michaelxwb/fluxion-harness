from __future__ import annotations

import asyncio
import sys

from alembic import context
from sqlalchemy import Connection, pool
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_engine_from_config

config = context.config
# 连接串**只来自 alembic.ini**（不读环境变量）：迁移配置与应用配置分离，
# 换环境就改 ini 或用 `alembic -c <另一份 ini>`；空值直接失败，不做静默回落。
_url = (config.get_main_option("sqlalchemy.url") or "").strip()
if not _url:
    raise RuntimeError(
        "alembic.ini 的 sqlalchemy.url 为空——迁移只认该文件（不读环境变量）；"
        "请填入目标库连接串，或用 `-c <另一份 ini>` 指定。"
    )
config.set_main_option("sqlalchemy.url", _url)

target_metadata = None


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


_DEADLOCK_SQLSTATE = "40P01"
_DEADLOCK_ATTEMPTS = 5


def _is_deadlock(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "sqlstate", None) == _DEADLOCK_SQLSTATE:
            return True
        current = current.orig if isinstance(current, DBAPIError) else current.__cause__
    return False


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section) or {},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        for attempt in range(1, _DEADLOCK_ATTEMPTS + 1):
            try:
                async with connectable.connect() as connection:
                    await connection.run_sync(do_run_migrations)
                return
            except DBAPIError as exc:
                if not _is_deadlock(exc) or attempt == _DEADLOCK_ATTEMPTS:
                    raise
                print(
                    f"db_migrate: deadlock detected, retrying ({attempt}/{_DEADLOCK_ATTEMPTS - 1})",
                    file=sys.stderr,
                )
                await asyncio.sleep(0.5 * attempt)
    finally:
        await connectable.dispose()


asyncio.run(run_async_migrations())
