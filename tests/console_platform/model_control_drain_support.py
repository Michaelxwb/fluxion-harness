"""Console tests: seed real Redis model-control drain state via contracts keys (TASK-009)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from muad_common import SharedSettings
from muad_common.redis_client import create_redis_client
from muad_contracts.model_control import (
    live_cred_key,
    live_group_key,
    meta_key,
)


def create_console_redis_client() -> Any:
    settings = SharedSettings()
    if not settings.redis_url:
        raise RuntimeError("tests require REDIS_URL")
    return create_redis_client(
        settings.redis_url,
        mode=settings.redis_mode,
        seeds=[item.strip() for item in (settings.redis_cluster_seeds or "").split(",") if item.strip()],
        decode_responses=True,
    )


async def ensure_meta_ready(client: Any, tenant_id: str) -> str:
    meta = meta_key(tenant_id)
    raw = await client.execute_command(
        "EVAL",
        "return string.match(redis.call('INFO','server'), 'run_id:([0-9a-f]+)')",
        1,
        meta,
    )
    run_id = raw.decode() if isinstance(raw, bytes) else str(raw)
    await client.hset(
        meta,
        mapping={
            "schema": "v1",
            "server_run_id": run_id,
            "control_state": "READY",
            "gen": "1",
        },
    )
    return meta


async def set_credential_live(
    client: Any,
    tenant_id: str,
    credential_id: str | UUID,
    *,
    live: bool,
    attempt_id: str | None = None,
) -> None:
    await ensure_meta_ready(client, tenant_id)
    key = live_cred_key(tenant_id, UUID(str(credential_id)))
    if live:
        await client.sadd(key, attempt_id or f"attempt-{uuid4().hex}")
    else:
        await client.delete(key)


async def set_group_live(
    client: Any,
    tenant_id: str,
    group_id: str | UUID,
    *,
    live: bool,
    attempt_id: str | None = None,
) -> None:
    await ensure_meta_ready(client, tenant_id)
    key = live_group_key(tenant_id, UUID(str(group_id)))
    if live:
        await client.sadd(key, attempt_id or f"attempt-{uuid4().hex}")
    else:
        await client.delete(key)


async def seed_ready_meta(tenant_id: str) -> None:
    client = create_console_redis_client()
    try:
        await ensure_meta_ready(client, tenant_id)
    finally:
        await client.aclose()


__all__ = [
    "create_console_redis_client",
    "ensure_meta_ready",
    "seed_ready_meta",
    "set_credential_live",
    "set_group_live",
]
