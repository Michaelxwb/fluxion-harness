"""TASK-010: Console API-30 auth/CSRF/tenant, authorization-before-runtime order and audit binding."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import sqlalchemy as sa
from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    ready_control,
    redis_client,
    seed_member,
    seed_model,
)
from httpx import ASGITransport, AsyncClient
from muad_agent_runtime.application import model_control_admin as runtime_admin_module
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.infrastructure.db import get_session_factory as runtime_session_factory
from muad_agent_runtime.main import app as runtime_app
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_console_platform.api.security import CSRF_COOKIE, CSRF_HEADER
from muad_console_platform.application import model_control_admin_service as admin_module
from muad_console_platform.application.auth_service import hash_password
from muad_console_platform.application.model_control_admin_service import (
    RuntimeModelControlAdminClient,
)
from muad_console_platform.infrastructure.db import get_session_factory as console_session_factory
from muad_console_platform.infrastructure.models.auth import ROLE_BUILDER, ConsoleAccount
from muad_console_platform.infrastructure.models.control import ConfigAuditLog
from muad_console_platform.main import app as console_app
from muad_contracts.model_control import (
    ADMIN_SETTLE_AUTHORIZE_ACTION,
    ADMIN_SETTLE_RESULT_ACTION,
    admin_settle_authorization_audit_id,
    admin_settle_evidence_digest,
    admin_settle_result_audit_id,
    cap_key_resource_key,
)
from muad_contracts.model_pool import (
    ModelCapacityReservationRequest,
    ModelTokenUsage,
    RunCallOwner,
)
from sqlalchemy import text

from console_platform.conftest import ADMIN_PASSWORD, TenantContext
from tests.internal_service import TOKEN as INTERNAL_SERVICE_TOKEN

pytestmark = pytest.mark.integration
URL = "/api/v1/model-control/unknown/{attempt}/settle"


def _h(ctx: TenantContext) -> dict[str, str]:
    return {"X-Tenant-Id": ctx.tenant_id}


def _body(
    action_id: str,
    *,
    outcome: str = "ADMIN_SETTLED",
    usage: dict[str, int] | None = None,
    remote_completion: dict[str, Any] | None = None,
    admin_override: bool = True,
    override_reason: str | None = "verified provider state",
) -> dict[str, Any]:
    return {
        "action_id": action_id,
        "outcome": outcome,
        "usage": usage,
        "remote_completion": remote_completion,
        "admin_override": admin_override,
        "override_reason": override_reason,
    }


async def _seed_runtime(tenant: TenantContext, *, key_max: int = 4) -> MemberSeed:
    await ready_control(tenant.tenant_id)
    return await seed_member(tenant.tenant_id, tenant.model_id, max_inflight=key_max)


async def _seed_unknown(seed: MemberSeed, *, tokens: int = 100) -> uuid.UUID:
    service = ModelCapacityService(runtime_session_factory)
    reservation = await service.reserve(
        tenant_id=seed.tenant_id,
        lease_owner="rt-admin",
        request=ModelCapacityReservationRequest(
            call_attempt_id=uuid.uuid4(),
            model_id=seed.model_id,
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
            credential_revision=1,
            key_resource_id=seed.key_resource_id,
            quota_group_id=seed.quota_group_id,
            owner=RunCallOwner(run_id=uuid.uuid4()),
            workload="INTERACTIVE",
            deadline_at=future(300),
            reserved_tokens=tokens,
        ),
    )
    unknown = await service.mark_unknown(
        tenant_id=seed.tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner="rt-admin",
        routing=reservation.routing,
    )
    assert unknown.state == "UNKNOWN"
    return reservation.call_attempt_id


async def _console_audit(audit_id: uuid.UUID) -> ConfigAuditLog | None:
    async with console_session_factory()() as session:
        return await session.get(ConfigAuditLog, audit_id)


async def _audit_rows_for_attempt(attempt_id: uuid.UUID) -> list[ConfigAuditLog]:
    async with console_session_factory()() as session:
        rows = await session.scalars(
            sa.select(ConfigAuditLog)
            .where(ConfigAuditLog.resource_id == attempt_id)
            .order_by(ConfigAuditLog.create_time)
        )
        return list(rows)


async def _evidence_state(attempt_id: uuid.UUID) -> tuple[str, str | None, Any]:
    async with runtime_session_factory()() as session:
        row = (
            await session.execute(
                text(
                    "SELECT state, outcome, settled_at FROM runtime.model_call_evidence"
                    " WHERE id = :id"
                ),
                {"id": attempt_id},
            )
        ).mappings().one()
        return str(row["state"]), row["outcome"], row["settled_at"]


async def _cap(tenant_id: str, seed: MemberSeed) -> tuple[int, int, int]:
    client = await redis_client()
    try:
        fields = dict(
            await client.hgetall(cap_key_resource_key(tenant_id, seed.key_resource_id))
        )
    finally:
        await client.aclose()
    return int(fields["inflight"]), int(fields["req"]), int(fields["tokens"])


async def _admin_account_id(tenant_id: str) -> uuid.UUID:
    async with console_session_factory()() as session:
        account_id = await session.scalar(
            text(
                "SELECT id FROM control.console_account"
                " WHERE tenant_id = :tenant_id AND role = 'ADMIN'"
                " ORDER BY create_time LIMIT 1"
            ),
            {"tenant_id": tenant_id},
        )
    assert account_id is not None
    return account_id


async def _make_builder_client(tenant_id: str) -> AsyncClient:
    username = f"builder-{uuid.uuid4()}"
    async with console_session_factory()() as session:
        session.add(
            ConsoleAccount(
                tenant_id=tenant_id,
                username=username,
                display_name="Console Builder",
                password_hash=hash_password(ADMIN_PASSWORD),
                role=ROLE_BUILDER,
            )
        )
        await session.commit()
    client = AsyncClient(transport=ASGITransport(app=console_app), base_url="http://test")
    login = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": ADMIN_PASSWORD},
        headers={"X-Tenant-Id": tenant_id},
    )
    assert login.status_code == 200
    token = client.cookies.get(CSRF_COOKIE)
    assert token
    client.headers[CSRF_HEADER] = token
    return client


@pytest.fixture
async def runtime_client(tenant: TenantContext) -> AsyncIterator[RuntimeModelControlAdminClient]:
    client = RuntimeModelControlAdminClient(
        "http://runtime",
        service_token=INTERNAL_SERVICE_TOKEN,
        transport=ASGITransport(app=runtime_app),
    )
    console_app.state.model_control_admin_client = client
    try:
        yield client
    finally:
        console_app.state.model_control_admin_client = None
        await client.aclose()


class _RecordingRuntime:
    def __init__(self, inner: RuntimeModelControlAdminClient) -> None:
        self.inner = inner
        self.calls = 0
        self.seen_auth: tuple[str, uuid.UUID, dict[str, Any] | None] | None = None

    async def settle_unknown(self, *, tenant_id: str, call_attempt_id: uuid.UUID,
                             request: Any, trace_id: str = "") -> Any:
        self.calls += 1
        audit_id = admin_settle_authorization_audit_id(tenant_id, request.action_id)
        row = await _console_audit(audit_id)
        if row is None:
            self.seen_auth = ("missing", call_attempt_id, None)
        else:
            self.seen_auth = (
                row.action,
                row.resource_id,
                row.after_json if isinstance(row.after_json, dict) else None,
            )
        if self.calls == 1:
            assert await _evidence_state(call_attempt_id) == ("UNKNOWN", None, None)
        return await self.inner.settle_unknown(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            request=request,
            trace_id=trace_id,
        )


class _FailingRuntime:
    def __init__(self, inner: RuntimeModelControlAdminClient) -> None:
        self.inner = inner
        self.calls = 0

    async def settle_unknown(self, *, tenant_id: str, call_attempt_id: uuid.UUID,
                             request: Any, trace_id: str = "") -> Any:
        self.calls += 1
        if self.calls == 1:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return await self.inner.settle_unknown(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            request=request,
            trace_id=trace_id,
        )


async def test_admin_settle_audits_before_runtime_and_result_is_idempotent(
    client: AsyncClient, tenant: TenantContext, runtime_client: RuntimeModelControlAdminClient
) -> None:
    seed = await _seed_runtime(tenant)
    attempt_id = await _seed_unknown(seed)
    actor_id = await _admin_account_id(tenant.tenant_id)
    action_id = str(uuid.uuid4())
    body = _body(action_id, usage={"input_tokens": 3, "output_tokens": 4}, override_reason="ok")
    recorder = _RecordingRuntime(runtime_client)
    console_app.state.model_control_admin_client = recorder

    response = await client.post(
        URL.format(attempt=attempt_id), json=body, headers=_h(tenant)
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["state"] == "SETTLED" and data["outcome"] == "ADMIN_SETTLED"
    assert data["released"] is True and data["idempotent"] is False
    assert data["usage"] == {"input_tokens": 3, "output_tokens": 4}
    assert seed.api_key not in response.text and "sk-ctrl" not in response.text

    auth_id = admin_settle_authorization_audit_id(tenant.tenant_id, action_id)
    result_id = admin_settle_result_audit_id(tenant.tenant_id, action_id)
    assert recorder.calls == 1
    assert recorder.seen_auth is not None and recorder.seen_auth[0] == ADMIN_SETTLE_AUTHORIZE_ACTION
    auth_row = await _console_audit(auth_id)
    assert auth_row is not None and auth_row.id == auth_id
    assert auth_row.tenant_id == tenant.tenant_id
    assert auth_row.actor_user_id == actor_id
    assert auth_row.resource_id == attempt_id
    assert auth_row.action == ADMIN_SETTLE_AUTHORIZE_ACTION
    assert auth_row.after_json == {
        "action_id": action_id,
        "operation": "SETTLE_UNKNOWN",
        "call_attempt_id": str(attempt_id),
        "actor_user_id": str(actor_id),
        "evidence_digest": admin_settle_evidence_digest(
            call_attempt_id=attempt_id,
            outcome="ADMIN_SETTLED",
            usage=ModelTokenUsage(input_tokens=3, output_tokens=4),
            remote_completion=None,
            admin_override=True,
            override_reason="ok",
        ),
        "outcome": "ADMIN_SETTLED",
        "usage": {"input": 3, "output": 4},
        "remote_completion": None,
        "admin_override": True,
        "override_reason": "ok",
    }
    result_row = await _console_audit(result_id)
    assert result_row is not None and result_row.action == ADMIN_SETTLE_RESULT_ACTION
    assert result_row.after_json is not None
    assert result_row.after_json["action_id"] == action_id
    assert result_row.after_json["state"] == "SETTLED"
    assert result_row.after_json["released"] is True
    assert result_row.after_json["usage"] == {"input": 3, "output": 4}
    settled_state = await _evidence_state(attempt_id)
    assert settled_state[0] == "SETTLED" and settled_state[1] == "ADMIN_SETTLED"
    assert await _cap(tenant.tenant_id, seed) == (0, 0, 7)

    repeat = await client.post(URL.format(attempt=attempt_id), json=body, headers=_h(tenant))
    assert repeat.status_code == 200, repeat.text
    again = repeat.json()["data"]
    assert again["released"] is False and again["idempotent"] is True
    assert recorder.calls == 2
    assert len(await _audit_rows_for_attempt(attempt_id)) == 2
    assert (await _console_audit(result_id)).after_json["released"] is True
    assert (await _evidence_state(attempt_id))[2] == settled_state[2]
    assert await _cap(tenant.tenant_id, seed) == (0, 0, 7)
    async with console_session_factory()() as session:
        blobs = list(
            await session.scalars(
                text(
                    "SELECT after_json::text FROM control.config_audit_log"
                    " WHERE tenant_id = :tenant_id"
                ).bindparams(tenant_id=tenant.tenant_id)
            )
        )
    assert all(seed.api_key not in blob for blob in blobs if blob)


async def test_authorization_failure_does_not_release_and_same_action_retries(
    client: AsyncClient, tenant: TenantContext, runtime_client: RuntimeModelControlAdminClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await _seed_runtime(tenant)
    attempt_id = await _seed_unknown(seed)
    action_id = str(uuid.uuid4())
    body = _body(action_id)
    console_app.state.model_control_admin_client = runtime_client
    real_write = admin_module.write_config_audit
    failed = {"done": False}

    async def flaky_write(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("action") == ADMIN_SETTLE_AUTHORIZE_ACTION and not failed["done"]:
            failed["done"] = True
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        await real_write(*args, **kwargs)

    monkeypatch.setattr(admin_module, "write_config_audit", flaky_write)
    recorder = _RecordingRuntime(runtime_client)
    console_app.state.model_control_admin_client = recorder
    first = await client.post(URL.format(attempt=attempt_id), json=body, headers=_h(tenant))
    assert first.status_code == 500
    assert recorder.calls == 0
    assert await _audit_rows_for_attempt(attempt_id) == []
    assert (await _evidence_state(attempt_id))[0] == "UNKNOWN"
    lease = await default_model_control_store().get_lease_fields(tenant.tenant_id, attempt_id)
    assert lease is not None and lease["state"] == "UNKNOWN"

    retry = await client.post(URL.format(attempt=attempt_id), json=body, headers=_h(tenant))
    assert retry.status_code == 200, retry.text
    assert recorder.calls == 1
    rows = await _audit_rows_for_attempt(attempt_id)
    assert [row.action for row in rows] == [
        ADMIN_SETTLE_AUTHORIZE_ACTION,
        ADMIN_SETTLE_RESULT_ACTION,
    ]
    assert (await _evidence_state(attempt_id))[0] == "SETTLED"


async def test_retry_after_runtime_crash_redis_failure_and_result_audit_failure(
    client: AsyncClient, tenant: TenantContext, runtime_client: RuntimeModelControlAdminClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await _seed_runtime(tenant)

    # 1) auth committed, crash before Runtime call -> retry same action_id continues.
    first_attempt = await _seed_unknown(seed)
    first_action = str(uuid.uuid4())
    flaky = _FailingRuntime(runtime_client)
    console_app.state.model_control_admin_client = flaky
    failed_call = await client.post(
        URL.format(attempt=first_attempt),
        json=_body(first_action),
        headers=_h(tenant),
    )
    assert failed_call.status_code == 500
    auth_first = admin_settle_authorization_audit_id(tenant.tenant_id, first_action)
    assert await _console_audit(auth_first) is not None
    assert await _console_audit(admin_settle_result_audit_id(tenant.tenant_id, first_action)) is None
    assert (await _evidence_state(first_attempt))[0] == "UNKNOWN"
    retried = await client.post(
        URL.format(attempt=first_attempt),
        json=_body(first_action),
        headers=_h(tenant),
    )
    assert retried.status_code == 200, retried.text
    assert flaky.calls == 2
    assert len(await _audit_rows_for_attempt(first_attempt)) == 2

    # 2) PG committed, Redis SETTLE fails -> PG stays SETTLED; retry releases once.
    second_attempt = await _seed_unknown(seed)
    second_action = str(uuid.uuid4())
    console_app.state.model_control_admin_client = runtime_client
    original_redis = runtime_admin_module.ModelControlAdminService._settle_redis
    redis_calls = {"n": 0}

    async def flaky_redis(self: Any, **kwargs: Any) -> bool:
        redis_calls["n"] += 1
        if redis_calls["n"] == 1:
            raise AppError(ErrorCode.MODEL_CAPACITY_UNAVAILABLE)
        return await original_redis(self, **kwargs)

    monkeypatch.setattr(
        runtime_admin_module.ModelControlAdminService, "_settle_redis", flaky_redis
    )
    redis_failed = await client.post(
        URL.format(attempt=second_attempt),
        json=_body(second_action),
        headers=_h(tenant),
    )
    assert redis_failed.status_code == 503
    assert redis_failed.json()["code"] == "MODEL_CAPACITY_UNAVAILABLE"
    assert (await _evidence_state(second_attempt))[0] == "SETTLED"
    lease = await default_model_control_store().get_lease_fields(tenant.tenant_id, second_attempt)
    assert lease is not None and lease["state"] == "UNKNOWN"
    assert await _cap(tenant.tenant_id, seed) == (1, 1, 100)
    assert await _console_audit(
        admin_settle_result_audit_id(tenant.tenant_id, second_action)
    ) is None
    redis_retry = await client.post(
        URL.format(attempt=second_attempt),
        json=_body(second_action),
        headers=_h(tenant),
    )
    assert redis_retry.status_code == 200, redis_retry.text
    assert redis_retry.json()["data"]["released"] is True
    assert redis_retry.json()["data"]["idempotent"] is True
    assert await _cap(tenant.tenant_id, seed) == (0, 0, 0)
    monkeypatch.setattr(
        runtime_admin_module.ModelControlAdminService, "_settle_redis", original_redis
    )

    # 3) Runtime settled but result audit write fails -> retry backfills once, no double release.
    third_attempt = await _seed_unknown(seed)
    third_action = str(uuid.uuid4())
    real_write = admin_module.write_config_audit
    audit_failed = {"done": False}

    async def flaky_result_audit(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("action") == ADMIN_SETTLE_RESULT_ACTION and not audit_failed["done"]:
            audit_failed["done"] = True
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        await real_write(*args, **kwargs)

    monkeypatch.setattr(admin_module, "write_config_audit", flaky_result_audit)
    result_failed = await client.post(
        URL.format(attempt=third_attempt),
        json=_body(third_action),
        headers=_h(tenant),
    )
    assert result_failed.status_code == 500
    settled_before = await _evidence_state(third_attempt)
    assert settled_before[0] == "SETTLED"
    lease = await default_model_control_store().get_lease_fields(tenant.tenant_id, third_attempt)
    assert lease is not None and lease["state"] == "SETTLED"
    assert await _cap(tenant.tenant_id, seed) == (0, 0, 0)
    assert await _console_audit(
        admin_settle_result_audit_id(tenant.tenant_id, third_action)
    ) is None
    backfill = await client.post(
        URL.format(attempt=third_attempt),
        json=_body(third_action),
        headers=_h(tenant),
    )
    assert backfill.status_code == 200, backfill.text
    assert backfill.json()["data"]["released"] is False
    result_row = await _console_audit(
        admin_settle_result_audit_id(tenant.tenant_id, third_action)
    )
    assert result_row is not None and result_row.after_json is not None
    assert result_row.after_json["action_id"] == third_action
    assert (await _evidence_state(third_attempt))[2] == settled_before[2]
    assert await _cap(tenant.tenant_id, seed) == (0, 0, 0)
    assert len(await _audit_rows_for_attempt(third_attempt)) == 2


async def test_admin_entry_authz_action_id_binding_and_cross_tenant_rejection(
    client: AsyncClient, tenant: TenantContext, runtime_client: RuntimeModelControlAdminClient
) -> None:
    seed = await _seed_runtime(tenant)
    attempt_one = await _seed_unknown(seed)
    attempt_two = await _seed_unknown(seed)
    admin_id = await _admin_account_id(tenant.tenant_id)
    action_id = str(uuid.uuid4())
    body = _body(action_id, admin_override=True, override_reason="r1")

    # CSRF and admin-role guards reject before any audit/state mutation.
    token = client.headers.pop(CSRF_HEADER)
    try:
        no_csrf = await client.post(URL.format(attempt=attempt_one), json=body, headers=_h(tenant))
    finally:
        client.headers[CSRF_HEADER] = token
    assert no_csrf.status_code == 403 and no_csrf.json()["code"] == "FORBIDDEN"
    anonymous = AsyncClient(transport=ASGITransport(app=console_app), base_url="http://test")
    async with anonymous:
        unauth = await anonymous.post(
            URL.format(attempt=attempt_one), json=body, headers=_h(tenant)
        )
    assert unauth.status_code == 401 and unauth.json()["code"] == "UNAUTHORIZED"
    builder = await _make_builder_client(tenant.tenant_id)
    try:
        forbidden = await builder.post(
            URL.format(attempt=attempt_one), json=body, headers=_h(tenant)
        )
    finally:
        await builder.aclose()
    assert forbidden.status_code == 403 and forbidden.json()["code"] == "FORBIDDEN"
    assert await _audit_rows_for_attempt(attempt_one) == []
    assert (await _evidence_state(attempt_one))[0] == "UNKNOWN"

    created = await client.post(URL.format(attempt=attempt_one), json=body, headers=_h(tenant))
    assert created.status_code == 200, created.text
    assert len(await _audit_rows_for_attempt(attempt_one)) == 2

    # Same action_id with a different actor (another ADMIN in the same tenant) is rejected.
    second_admin = AsyncClient(transport=ASGITransport(app=console_app), base_url="http://test")
    username = f"admin2-{uuid.uuid4()}"
    async with console_session_factory()() as session:
        session.add(
            ConsoleAccount(
                tenant_id=tenant.tenant_id,
                username=username,
                display_name="Second Admin",
                password_hash=hash_password(ADMIN_PASSWORD),
                role="ADMIN",
            )
        )
        await session.commit()
    async with second_admin:
        login = await second_admin.post(
            "/api/v1/auth/login",
            json={"username": username, "password": ADMIN_PASSWORD},
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
        assert login.status_code == 200
        second_admin.headers[CSRF_HEADER] = second_admin.cookies.get(CSRF_COOKIE) or ""
        actor_changed = await second_admin.post(
            URL.format(attempt=attempt_one), json=body, headers=_h(tenant)
        )
    assert actor_changed.status_code == 409 and actor_changed.json()["code"] == "COMMON_CONFLICT"

    # Same action_id with a different attempt, reason, or operation field is rejected.
    attempt_changed = await client.post(
        URL.format(attempt=attempt_two), json=body, headers=_h(tenant)
    )
    assert attempt_changed.status_code == 409
    assert attempt_changed.json()["code"] == "COMMON_CONFLICT"
    reason_changed = await client.post(
        URL.format(attempt=attempt_one),
        json=_body(action_id, override_reason="r2"),
        headers=_h(tenant),
    )
    assert reason_changed.status_code == 409
    assert reason_changed.json()["code"] == "COMMON_CONFLICT"
    operation_changed = await client.post(
        URL.format(attempt=attempt_one),
        json={**_body(action_id), "operation": "OTHER"},
        headers=_h(tenant),
    )
    assert operation_changed.status_code == 422
    invalid = await client.post(
        URL.format(attempt=attempt_two),
        json=_body(str(uuid.uuid4()), outcome="SUCCEEDED", admin_override=False,
                   override_reason=None),
        headers=_h(tenant),
    )
    assert invalid.status_code == 422
    assert await _audit_rows_for_attempt(attempt_two) == []
    assert (await _evidence_state(attempt_two))[0] == "UNKNOWN"
    assert len(await _audit_rows_for_attempt(attempt_one)) == 2

    # Cross-tenant attempt: Console tenant stays account tenant even with a foreign header.
    other_tenant = f"other-{uuid.uuid4().hex[:12]}"
    other_model = await seed_model(other_tenant)
    other_seed = await seed_member(other_tenant, other_model, max_inflight=2)
    await ready_control(other_tenant)
    other_attempt = await _seed_unknown(other_seed)
    cross = await client.post(
        URL.format(attempt=other_attempt),
        json=_body(str(uuid.uuid4())),
        headers={"X-Tenant-Id": other_tenant},
    )
    assert cross.status_code == 404 and cross.json()["code"] == "COMMON_NOT_FOUND"
    assert (await _evidence_state(other_attempt))[0] == "UNKNOWN"
    other_lease = await default_model_control_store().get_lease_fields(
        other_tenant, other_attempt
    )
    assert other_lease is not None and other_lease["state"] == "UNKNOWN"
    async with console_session_factory()() as session:
        other_audits = await session.scalar(
            text(
                "SELECT count(*) FROM control.config_audit_log WHERE tenant_id = :tenant_id"
            ),
            {"tenant_id": other_tenant},
        )
    assert other_audits == 0
    assert admin_id == await _admin_account_id(tenant.tenant_id)
