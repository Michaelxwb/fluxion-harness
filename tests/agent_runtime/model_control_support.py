"""TASK-007 harness: real PG control config + Redis control readiness helpers."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from muad_agent_runtime.application.model_capacity_service import default_model_control_store
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_common import SharedSettings
from muad_contracts.model_control import active_expiry_key, lease_key
from muad_contracts.model_pool import derive_model_key_resource_id
from redis.asyncio import Redis


@dataclass(frozen=True, slots=True)
class MemberSeed:
    tenant_id: str
    model_id: uuid.UUID
    deployment_id: uuid.UUID
    credential_id: uuid.UUID
    key_resource_id: uuid.UUID
    quota_group_id: uuid.UUID | None
    api_key: str
    digest: str


async def seed_model(tenant_id: str, *, model_id: uuid.UUID | None = None,
                     model_enabled: bool = True) -> uuid.UUID:
    model_id = model_id or uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO control.model_definition (id, tenant_id, key, name, model_id,"
                " provider_key, params_json, enabled) VALUES (:id, :tenant_id, :key, :name,"
                " 'gpt-4o-mini', 'openai', '{}'::jsonb, :enabled)"
            ).bindparams(
                id=model_id,
                tenant_id=tenant_id,
                key=f"model-{uuid.uuid4().hex[:10]}",
                name="control-model",
                enabled=model_enabled,
            )
        )
        await session.commit()
    return model_id


async def seed_quota_group(tenant_id: str, *, max_inflight: int, rpm: int | None = None,
                           tpm: int | None = None) -> uuid.UUID:
    group_id = uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO control.model_quota_group (id, tenant_id, key, rpm, tpm, max_inflight,"
                " revision) VALUES (:id, :tenant_id, :key, :rpm, :tpm, :max_inflight, 1)"
            ).bindparams(
                id=group_id,
                tenant_id=tenant_id,
                key=f"group-{uuid.uuid4().hex[:10]}",
                rpm=rpm,
                tpm=tpm,
                max_inflight=max_inflight,
            )
        )
        await session.commit()
    return group_id


async def seed_member(tenant_id: str, model_id: uuid.UUID, *, max_inflight: int = 4,
                      weight: int = 1, quota_group_id: uuid.UUID | None = None,
                      credential_enabled: bool = True, deployment_enabled: bool = True,
                      model_enabled: bool = True) -> MemberSeed:
    credential_id, deployment_id = uuid.uuid4(), uuid.uuid4()
    api_key = f"sk-ctrl-{uuid.uuid4().hex}"
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO control.model_credential (id, tenant_id, key, provider_key, base_url,"
                " api_key, api_key_digest, quota_group_id, max_inflight, enabled, revision)"
                " VALUES (:id, :tenant_id, :key, 'openai', 'https://api.example.com/v1', :api_key,"
                " :digest, :quota_group_id, :max_inflight, :enabled, 1)"
            ).bindparams(
                id=credential_id,
                tenant_id=tenant_id,
                key=f"cred-{uuid.uuid4().hex[:10]}",
                api_key=api_key,
                digest=digest,
                quota_group_id=quota_group_id,
                max_inflight=max_inflight,
                enabled=credential_enabled,
            )
        )
        await session.execute(
            sa.text(
                "INSERT INTO control.model_deployment (id, tenant_id, key, model_id, credential_id,"
                " weight, enabled) VALUES (:id, :tenant_id, :key, :model_id, :credential_id,"
                " :weight, :enabled)"
            ).bindparams(
                id=deployment_id,
                tenant_id=tenant_id,
                key=f"member-{uuid.uuid4().hex[:10]}",
                model_id=model_id,
                credential_id=credential_id,
                weight=weight,
                enabled=deployment_enabled,
            )
        )
        if not model_enabled:
            await session.execute(
                sa.text("UPDATE control.model_definition SET enabled = false WHERE id = :id"),
                {"id": model_id},
            )
        await session.commit()
    return MemberSeed(
        tenant_id=tenant_id,
        model_id=model_id,
        deployment_id=deployment_id,
        credential_id=credential_id,
        key_resource_id=derive_model_key_resource_id(tenant_id, "openai", digest),
        quota_group_id=quota_group_id,
        api_key=api_key,
        digest=digest,
    )


async def ready_control(tenant_id: str) -> None:
    store = default_model_control_store()
    owner = f"init-leader-{uuid.uuid4().hex}"
    acquired = await store.leader_acquire(
        tenant_id,
        loop_name="model-control-recovery",
        scope="tenant",
        owner=owner,
        ttl_ms=30_000,
    )
    if not acquired.acquired:
        raise RuntimeError("failed to acquire recovery leader in test helper")
    try:
        state = await store.rebuild_begin(
            tenant_id, recovery_id=f"init-{uuid.uuid4().hex}", owner=owner
        )
        await store.rebuild_finish(
            tenant_id, gen=state.gen, recovery_id=state.recovery_id, owner=owner
        )
    finally:
        await store.leader_release(
            tenant_id,
            loop_name="model-control-recovery",
            scope="tenant",
            owner=owner,
        )


async def insert_execution(tenant_id: str, *, actor_user_id: uuid.UUID,
                           status: str = "RUNNING") -> uuid.UUID:
    execution_id = uuid.uuid4()
    snapshot = '{"schema_version": 4, "mode": "AGENTIC"}'
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO task.task_execution (id, tenant_id, agent_id, actor_user_id,"
                " trigger_type, status, input_json, execution_snapshot_json, snapshot_hash,"
                " idempotency_key) VALUES (:id, :tenant_id, :agent_id, :actor_user_id, 'SCHEDULE',"
                " :status, '{}'::jsonb, CAST(:snapshot AS jsonb), :hash, :idem)"
            ).bindparams(
                id=execution_id,
                tenant_id=tenant_id,
                agent_id=uuid.uuid4(),
                actor_user_id=actor_user_id,
                status=status,
                snapshot=snapshot,
                hash="sha256:" + hashlib.sha256(snapshot.encode()).hexdigest(),
                idem=f"exec-{uuid.uuid4().hex}",
            )
        )
        await session.commit()
    return execution_id


def future(seconds: int = 120) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


async def redis_client() -> Redis:
    return Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)


async def expire_redis_lease(tenant_id: str, attempt_id: uuid.UUID) -> int:
    """Move the Redis lease deadline and active score into the past for tests."""
    client = await redis_client()
    try:
        past_ms = int(datetime.now(UTC).timestamp() * 1000) - 1000
        await client.hset(lease_key(tenant_id, attempt_id), "lease_until_ms", str(past_ms))
        await client.zadd(active_expiry_key(tenant_id), {str(attempt_id): past_ms})
        return past_ms
    finally:
        await client.aclose()


async def drop_control_keys(tenant_id: str) -> None:
    client = await redis_client()
    try:
        keys = [key async for key in client.scan_iter(match=f"muad:modelctl:{{{tenant_id}}}:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()
