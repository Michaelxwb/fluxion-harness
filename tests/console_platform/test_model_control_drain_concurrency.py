"""TASK-009: Console Redis drain reader, config row lock and fail-closed semantics."""

from __future__ import annotations

import asyncio
import uuid

import pytest
import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_console_platform.application.audit_service import AuditActor
from muad_console_platform.application.model_credential_service import ModelCredentialService
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.model_control_drain_reader import (
    ModelControlDrainReader,
    ModelControlDrainUnavailable,
)
from muad_console_platform.infrastructure.models.control import (
    ModelCredential,
    ModelQuotaGroup,
)
from muad_contracts.model_control import live_cred_key, live_group_key, meta_key
from muad_contracts.model_pool import ModelCredentialCreate, ModelCredentialUpdate

from console_platform.model_control_drain_support import (
    create_console_redis_client,
    ensure_meta_ready,
    set_credential_live,
    set_group_live,
)

pytestmark = pytest.mark.integration


def _tenant() -> str:
    return f"drain-{uuid.uuid4().hex}"


def _actor() -> AuditActor:
    return AuditActor(account_id=uuid.uuid4())


def _create_payload(group_id: uuid.UUID, *, max_inflight: int = 8) -> ModelCredentialCreate:
    return ModelCredentialCreate(
        key=f"cred-{uuid.uuid4().hex[:8]}",
        provider_key="openai",
        base_url="https://model.example/v1",
        quota_group_id=group_id,
        max_inflight=max_inflight,
        api_key="sk-drain-canary",
    )


def _update_payload(
    credential: ModelCredential, *, max_inflight: int, expected_revision: int
) -> ModelCredentialUpdate:
    return ModelCredentialUpdate(
        key=credential.key,
        provider_key=credential.provider_key,
        base_url=credential.base_url,
        quota_group_id=credential.quota_group_id,
        max_inflight=max_inflight,
        enabled=credential.enabled,
        expected_revision=expected_revision,
    )


async def _cleanup_tenant(tenant: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for statement in (
            "DELETE FROM control.model_credential WHERE tenant_id = :tenant_id",
            "DELETE FROM control.model_quota_group WHERE tenant_id = :tenant_id",
            "DELETE FROM control.config_audit_log WHERE tenant_id = :tenant_id",
        ):
            await session.execute(sa.text(statement), {"tenant_id": tenant})
        await session.commit()
    client = create_console_redis_client()
    try:
        keys = [
            meta_key(tenant),
            *[
                key
                async for key in client.scan_iter(
                    match=f"muad:modelctl:{{{tenant}}}:live:*"
                )
            ],
        ]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


async def _seed_credential(tenant: str) -> tuple[uuid.UUID, uuid.UUID]:
    factory = get_session_factory()
    async with factory() as session:
        group = ModelQuotaGroup(
            tenant_id=tenant,
            key=f"group-{uuid.uuid4().hex[:8]}",
            rpm=None,
            tpm=None,
            max_inflight=8,
        )
        session.add(group)
        await session.flush()
        credential = await ModelCredentialService(session).create_credential(
            tenant, _create_payload(group.id), _actor()
        )
        await session.commit()
        return credential.id, group.id


async def test_drain_reader_checks_ready_meta_and_fails_closed() -> None:
    tenant = _tenant()
    other = _tenant()
    client = create_console_redis_client()
    reader = ModelControlDrainReader(client)
    try:
        with pytest.raises(ModelControlDrainUnavailable):
            await reader.has_live_for_credential(tenant, uuid.uuid4())
        await ensure_meta_ready(client, tenant)
        await ensure_meta_ready(client, other)
        credential_id = uuid.uuid4()
        group_id = uuid.uuid4()
        assert await reader.has_live_for_credential(tenant, credential_id) is False
        assert await reader.has_live_for_group(tenant, group_id) is False
        await set_credential_live(client, tenant, credential_id, live=True)
        await set_group_live(client, tenant, group_id, live=True)
        assert await reader.has_live_for_credential(tenant, credential_id) is True
        assert await reader.has_live_for_group(tenant, group_id) is True
        assert await reader.has_live_for_credential(other, credential_id) is False
        await client.hset(meta_key(tenant), "control_state", "AUTO_RECOVERING")
        with pytest.raises(ModelControlDrainUnavailable):
            await reader.has_live_for_credential(tenant, credential_id)
        await ensure_meta_ready(client, tenant)
        await client.hset(meta_key(tenant), "server_run_id", "deadbeef")
        with pytest.raises(ModelControlDrainUnavailable):
            await reader.has_live_for_group(tenant, group_id)
        await client.delete(meta_key(tenant))
        with pytest.raises(ModelControlDrainUnavailable):
            await reader.has_live_for_credential(tenant, credential_id)
        assert await client.exists(live_cred_key(tenant, credential_id)) == 1
        assert await client.exists(live_group_key(tenant, group_id)) == 1
    finally:
        await client.aclose()
        await _cleanup_tenant(tenant)
        await _cleanup_tenant(other)


async def test_update_requires_live_drain_and_redis_unavailable_fails_closed() -> None:
    tenant = _tenant()
    client = create_console_redis_client()
    reader = ModelControlDrainReader(client)
    try:
        credential_id, group_id = await _seed_credential(tenant)
        await ensure_meta_ready(client, tenant)
        await set_credential_live(client, tenant, credential_id, live=True)
        factory = get_session_factory()
        async with factory() as session:
            async with session.begin():
                credential = await session.get(ModelCredential, credential_id)
                assert credential is not None
                with pytest.raises(AppError) as blocked:
                    await ModelCredentialService(session, drain_reader=reader).update_credential(
                        tenant,
                        credential_id,
                        _update_payload(credential, max_inflight=4, expected_revision=1),
                        1,
                        _actor(),
                    )
                assert blocked.value.code == ErrorCode.MODEL_CAPACITY_DRAIN_REQUIRED
        await set_credential_live(client, tenant, credential_id, live=False)
        async with factory() as session:
            async with session.begin():
                credential = await session.get(ModelCredential, credential_id)
                assert credential is not None
                updated = await ModelCredentialService(session, drain_reader=reader).update_credential(
                    tenant,
                    credential_id,
                    _update_payload(credential, max_inflight=4, expected_revision=1),
                    1,
                    _actor(),
                )
                assert updated.max_inflight == 4 and updated.revision == 2
        await client.delete(meta_key(tenant))
        async with factory() as session:
            async with session.begin():
                credential = await session.get(ModelCredential, credential_id)
                assert credential is not None
                with pytest.raises(AppError) as unavailable:
                    await ModelCredentialService(session, drain_reader=reader).update_credential(
                        tenant,
                        credential_id,
                        _update_payload(credential, max_inflight=2, expected_revision=2),
                        2,
                        _actor(),
                    )
                assert unavailable.value.code == ErrorCode.MODEL_CAPACITY_DRAIN_REQUIRED
    finally:
        await client.aclose()
        await _cleanup_tenant(tenant)


class _BlockingReader:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def has_live_for_credential(self, tenant_id: str, credential_id: uuid.UUID) -> bool:
        self.entered.set()
        await self.release.wait()
        return False

    async def has_live_for_group(self, tenant_id: str, group_id: uuid.UUID) -> bool:
        return False


class _NoLiveReader:
    async def has_live_for_credential(self, tenant_id: str, credential_id: uuid.UUID) -> bool:
        return False

    async def has_live_for_group(self, tenant_id: str, group_id: uuid.UUID) -> bool:
        return False


async def test_update_row_lock_serializes_concurrent_config_changes() -> None:
    tenant = _tenant()
    try:
        credential_id, _ = await _seed_credential(tenant)
        factory = get_session_factory()
        blocker = _BlockingReader()

        async def first() -> int:
            async with factory() as session:
                async with session.begin():
                    credential = await session.get(ModelCredential, credential_id)
                    assert credential is not None
                    updated = await ModelCredentialService(
                        session, drain_reader=blocker
                    ).update_credential(
                        tenant,
                        credential_id,
                        _update_payload(credential, max_inflight=6, expected_revision=1),
                        1,
                        _actor(),
                    )
                    return updated.revision

        async def second() -> int:
            async with factory() as session:
                async with session.begin():
                    credential = await session.get(ModelCredential, credential_id)
                    assert credential is not None
                    updated = await ModelCredentialService(
                        session, drain_reader=_NoLiveReader()  # type: ignore[arg-type]
                    ).update_credential(
                        tenant,
                        credential_id,
                        _update_payload(credential, max_inflight=4, expected_revision=2),
                        2,
                        _actor(),
                    )
                    return updated.revision

        first_task = asyncio.create_task(first())
        await asyncio.wait_for(blocker.entered.wait(), timeout=5)
        second_task = asyncio.create_task(second())
        await asyncio.sleep(0.05)
        assert not second_task.done(), "second update must wait on the config row FOR UPDATE lock"
        blocker.release.set()
        assert await first_task == 2
        assert await second_task == 3
    finally:
        await _cleanup_tenant(tenant)


async def test_drain_cache_uses_original_text_and_releases_only_its_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from muad_console_platform.infrastructure import model_control_drain_reader as drain

    first, second = AsyncMock(), AsyncMock()
    build = Mock(side_effect=[first, second])
    monkeypatch.setattr(drain, "create_redis_client", build)
    monkeypatch.setattr(drain, "_DEFAULT_READERS", {})
    monkeypatch.setenv("REDIS_CLUSTER_SEEDS", " node:1, node:1,")
    reader = drain.get_default_drain_reader()
    assert reader is drain.get_default_drain_reader()
    monkeypatch.setenv("REDIS_CLUSTER_SEEDS", "node:1,node:1")
    assert reader is not drain.get_default_drain_reader()
    assert [c.kwargs["seeds"] for c in build.call_args_list] == [["node:1", "node:1"]] * 2
    await drain.close_drain_readers()
    assert not drain._DEFAULT_READERS
    first.aclose.assert_awaited_once_with()
    second.aclose.assert_awaited_once_with()
