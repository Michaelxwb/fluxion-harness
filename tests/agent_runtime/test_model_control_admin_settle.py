"""TASK-010: API-30 admin settle on real PG + Redis + Console authorization facts."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from httpx import ASGITransport
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.application.model_control_admin import ModelControlAdminService
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import ModelControlUnavailable
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_agent_runtime.main import app as runtime_app
from muad_api import AppError, write_config_audit
from muad_api.error_codes import ErrorCode
from muad_contracts.model_control import (
    ADMIN_SETTLE_AUTHORIZE_ACTION,
    ADMIN_SETTLE_RESOURCE_TYPE,
    ModelControlAdminSettlement,
    ModelControlAdminSettlementRequest,
    admin_settle_authorization_audit_id,
    admin_settle_authorization_payload,
    admin_settle_evidence_digest,
)
from muad_contracts.model_pool import (
    ModelCapacityReservationRequest,
    ModelTokenUsage,
    ProbeCapacityRequest,
    RemoteCompletionProof,
    RunCallOwner,
)
from pydantic import ValidationError
from sqlalchemy import text

from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    ready_control,
    redis_client,
    seed_member,
    seed_model,
)

pytestmark = pytest.mark.integration
ADMIN_PATH = "/internal/model-capacity/admin/unknown/{attempt}/settle"
PROBE_PATH = "/internal/model-capacity/reservations"
from tests.internal_service import TOKEN as INTERNAL_TOKEN  # noqa: E402


async def _seed(*, key_max: int = 4) -> tuple[str, MemberSeed]:
    tenant_id = f"admin-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=key_max)
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, attempt: uuid.UUID | None = None, tokens: int = 100):
    return ModelCapacityReservationRequest(
        call_attempt_id=attempt or uuid.uuid4(),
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
    )


async def _seed_unknown(seed: MemberSeed, *, tokens: int = 100) -> tuple[uuid.UUID, uuid.UUID]:
    tenant_id = seed.tenant_id
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-admin", request=_request(seed, tokens=tokens)
    )
    unknown = await service.mark_unknown(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner="rt-admin",
        routing=reservation.routing,
    )
    assert unknown.state == "UNKNOWN"
    return reservation.call_attempt_id, reservation.reservation_id


def _admin_request(
    *,
    attempt_id: uuid.UUID,
    actor_id: uuid.UUID,
    action_id: str,
    outcome: str = "ADMIN_SETTLED",
    usage: ModelTokenUsage | None = None,
    remote_completion: RemoteCompletionProof | None = None,
    admin_override: bool = True,
    override_reason: str | None = "verified provider state",
) -> ModelControlAdminSettlementRequest:
    digest = admin_settle_evidence_digest(
        call_attempt_id=attempt_id,
        outcome=outcome,  # type: ignore[arg-type]
        usage=usage,
        remote_completion=remote_completion,
        admin_override=admin_override,
        override_reason=override_reason,
    )
    return ModelControlAdminSettlementRequest(
        action_id=action_id,
        actor_user_id=actor_id,
        outcome=outcome,  # type: ignore[arg-type]
        usage=usage,
        remote_completion=remote_completion,
        admin_override=admin_override,
        override_reason=override_reason,
        evidence_digest=digest,
    )


async def _authorize(
    *,
    tenant_id: str,
    attempt_id: uuid.UUID,
    actor_id: uuid.UUID,
    request: ModelControlAdminSettlementRequest,
) -> uuid.UUID:
    audit_id = admin_settle_authorization_audit_id(tenant_id, request.action_id)
    payload = admin_settle_authorization_payload(
        action_id=request.action_id,
        call_attempt_id=attempt_id,
        actor_user_id=request.actor_user_id,
        evidence_digest=request.evidence_digest,
        outcome=request.outcome,
        usage=request.usage,
        remote_completion=request.remote_completion,
        admin_override=request.admin_override,
        override_reason=request.override_reason,
    )
    async with get_session_factory()() as session:
        await write_config_audit(
            session,
            actor_user_id=actor_id,
            resource_type=ADMIN_SETTLE_RESOURCE_TYPE,
            resource_id=attempt_id,
            action=ADMIN_SETTLE_AUTHORIZE_ACTION,
            before=None,
            after=payload,
            tenant_id=tenant_id,
            audit_id=audit_id,
        )
        await session.commit()
    return audit_id


def _headers(tenant_id: str) -> dict[str, str]:
    return {"X-Tenant-Id": tenant_id, "X-Internal-Service": INTERNAL_TOKEN}


async def _api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=runtime_app), base_url="http://runtime")


async def _evidence(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


async def _cap_fields(tenant_id: str, seed: MemberSeed) -> dict[str, str]:
    from muad_contracts.model_control import cap_key_resource_key

    client = await redis_client()
    try:
        return dict(await client.hgetall(cap_key_resource_key(tenant_id, seed.key_resource_id)))
    finally:
        await client.aclose()


async def test_admin_settle_pg_then_redis_and_idempotent_retry() -> None:
    tenant_id, seed = await _seed(key_max=2)
    attempt_id, _ = await _seed_unknown(seed, tokens=100)
    actor_id = uuid.uuid4()
    action_id = str(uuid.uuid4())
    usage = ModelTokenUsage(input_tokens=10, output_tokens=20)
    request = _admin_request(
        attempt_id=attempt_id,
        actor_id=actor_id,
        action_id=action_id,
        outcome="ADMIN_SETTLED",
        usage=usage,
    )
    await _authorize(tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_id, request=request)
    async with await _api_client() as client:
        response = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["state"] == "SETTLED" and data["outcome"] == "ADMIN_SETTLED"
        assert data["usage"] == {"input_tokens": 10, "output_tokens": 20}
        assert data["released"] is True and data["idempotent"] is False

    row = await _evidence(attempt_id)
    assert row is not None and row.state == "SETTLED"
    assert row.outcome == "ADMIN_SETTLED"
    assert (row.input_tokens, row.output_tokens) == (10, 20)
    assert row.settled_at is not None and row.retention_until is not None
    lease = await default_model_control_store().get_lease_fields(tenant_id, attempt_id)
    assert lease is not None and lease["state"] == "SETTLED"
    assert lease["outcome"] == "ADMIN_SETTLED"
    cap = await _cap_fields(tenant_id, seed)
    assert (int(cap["inflight"]), int(cap["req"]), int(cap["tokens"])) == (0, 0, 30)

    # Same action_id + same content replays idempotently; no double release.
    async with await _api_client() as client:
        repeat = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
        assert repeat.status_code == 200, repeat.text
        again = repeat.json()["data"]
        assert again["state"] == "SETTLED" and again["released"] is False
        assert again["idempotent"] is True
    row_after = await _evidence(attempt_id)
    assert row_after is not None and row_after.settled_at == row.settled_at
    cap_after = await _cap_fields(tenant_id, seed)
    assert (int(cap_after["inflight"]), int(cap_after["req"]), int(cap_after["tokens"])) == (
        0,
        0,
        30,
    )


async def test_admin_settle_completion_evidence_branch_and_capacity_semantics() -> None:
    tenant_id, seed = await _seed(key_max=2)
    attempt_id, _ = await _seed_unknown(seed, tokens=100)
    actor_id = uuid.uuid4()
    action_id = str(uuid.uuid4())
    proof = RemoteCompletionProof(
        kind="PROVIDER_CONFIRMED", reference="provider-123", completed_at=datetime.now(UTC)
    )
    request = _admin_request(
        attempt_id=attempt_id,
        actor_id=actor_id,
        action_id=action_id,
        outcome="SUCCEEDED",
        usage=ModelTokenUsage(input_tokens=40, output_tokens=10),
        remote_completion=proof,
        admin_override=False,
        override_reason=None,
    )
    await _authorize(tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_id, request=request)
    async with await _api_client() as client:
        response = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["outcome"] == "SUCCEEDED" and data["released"] is True
    row = await _evidence(attempt_id)
    assert row is not None and row.state == "SETTLED" and row.outcome == "SUCCEEDED"
    lease = await default_model_control_store().get_lease_fields(tenant_id, attempt_id)
    assert lease is not None and lease["outcome"] == "SUCCEEDED"
    cap = await _cap_fields(tenant_id, seed)
    # SUCCEEDED keeps the request in the window and token usage is 50.
    assert (int(cap["inflight"]), int(cap["req"]), int(cap["tokens"])) == (0, 1, 50)


async def test_admin_settle_requires_authorization_and_rejects_content_tampering() -> None:
    tenant_id, seed = await _seed(key_max=4)
    attempt_id, _ = await _seed_unknown(seed, tokens=100)
    other_attempt, _ = await _seed_unknown(seed, tokens=100)
    actor_a, actor_b = uuid.uuid4(), uuid.uuid4()
    action_id = str(uuid.uuid4())
    request = _admin_request(attempt_id=attempt_id, actor_id=actor_a, action_id=action_id)

    async with await _api_client() as client:
        missing = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert missing.status_code == 403 and missing.json()["code"] == "FORBIDDEN"
    assert (await _evidence(attempt_id)).state == "UNKNOWN"

    await _authorize(
        tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_a, request=request
    )
    # Wrong actor, attempt, override reason, and digest all fail before PG/Redis mutation.
    wrong_actor = _admin_request(
        attempt_id=attempt_id, actor_id=actor_b, action_id=action_id
    )
    wrong_reason = _admin_request(
        attempt_id=attempt_id,
        actor_id=actor_a,
        action_id=action_id,
        override_reason="another reason",
    )
    wrong_attempt = _admin_request(
        attempt_id=other_attempt, actor_id=actor_a, action_id=action_id
    )
    wrong_digest = request.model_copy(update={"evidence_digest": "0" * 64})
    async with await _api_client() as client:
        for path_attempt, bad, expected_status, expected_code in (
            (attempt_id, wrong_actor, 409, "COMMON_CONFLICT"),
            (attempt_id, wrong_reason, 409, "COMMON_CONFLICT"),
            (other_attempt, wrong_attempt, 409, "COMMON_CONFLICT"),
            (attempt_id, wrong_digest, 422, "COMMON_VALIDATION_ERROR"),
        ):
            response = await client.post(
                ADMIN_PATH.format(attempt=path_attempt),
                json=bad.model_dump(mode="json"),
                headers=_headers(tenant_id),
            )
            assert response.status_code == expected_status, response.text
            assert response.json()["code"] == expected_code
        operation_tamper = request.model_copy(update={"operation": "OTHER"})
        response = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=operation_tamper.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
        assert response.status_code == 422

    for attempt in (attempt_id, other_attempt):
        row = await _evidence(attempt)
        assert row is not None and row.state == "UNKNOWN"
        lease = await default_model_control_store().get_lease_fields(tenant_id, attempt)
        assert lease is not None and lease["state"] == "UNKNOWN"
    cap = await _cap_fields(tenant_id, seed)
    assert (int(cap["inflight"]), int(cap["req"])) == (2, 2)

    # Direct service also verifies operation binding before any PG/Redis mutation.
    service = ModelControlAdminService(get_session_factory)
    with pytest.raises(AppError) as direct:
        await service.settle_unknown(
            tenant_id=tenant_id,
            call_attempt_id=attempt_id,
            request=operation_tamper,
        )
    assert direct.value.code == ErrorCode.COMMON_VALIDATION_ERROR

    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE control.config_audit_log"
                " SET after_json = jsonb_set(after_json, '{override_reason}',"
                " to_jsonb('tampered'::text))"
                " WHERE id = :id"
            ),
            {"id": admin_settle_authorization_audit_id(tenant_id, action_id)},
        )
        await session.commit()
    async with await _api_client() as client:
        tampered = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert tampered.status_code == 409 and tampered.json()["code"] == "COMMON_CONFLICT"
    assert (await _evidence(attempt_id)).state == "UNKNOWN"


async def test_admin_settle_not_sent_requires_explicit_override_and_releases_once() -> None:
    tenant_id, seed = await _seed(key_max=2)
    attempt_id, _ = await _seed_unknown(seed, tokens=100)
    actor_id, action_id = uuid.uuid4(), str(uuid.uuid4())
    request = _admin_request(
        attempt_id=attempt_id,
        actor_id=actor_id,
        action_id=action_id,
        outcome="NOT_SENT",
        admin_override=True,
        override_reason="confirmed never sent",
    )
    await _authorize(tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_id, request=request)
    async with await _api_client() as client:
        response = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["outcome"] == "NOT_SENT" and data["released"] is True
    row = await _evidence(attempt_id)
    assert row is not None and row.outcome == "NOT_SENT"
    assert row.input_tokens is None and row.output_tokens is None
    cap = await _cap_fields(tenant_id, seed)
    assert (int(cap["inflight"]), int(cap["req"]), int(cap["tokens"])) == (0, 0, 0)


async def test_admin_settle_rejects_non_unknown_and_public_api_still_rejects_not_sent() -> None:
    tenant_id, seed = await _seed(key_max=4)
    service = ModelCapacityService(get_session_factory)
    active = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-admin", request=_request(seed)
    )
    actor_id, action_id = uuid.uuid4(), str(uuid.uuid4())
    active_request = _admin_request(
        attempt_id=active.call_attempt_id, actor_id=actor_id, action_id=action_id
    )
    await _authorize(
        tenant_id=tenant_id,
        attempt_id=active.call_attempt_id,
        actor_id=actor_id,
        request=active_request,
    )
    async with await _api_client() as client:
        rejected_active = await client.post(
            ADMIN_PATH.format(attempt=active.call_attempt_id),
            json=active_request.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert rejected_active.status_code == 409
    assert rejected_active.json()["code"] == "MODEL_CALL_LEASE_LOST"
    row = await _evidence(active.call_attempt_id)
    assert row is not None and row.state == "ACTIVE"

    attempt_id, _ = await _seed_unknown(seed)
    first_action = str(uuid.uuid4())
    first = _admin_request(
        attempt_id=attempt_id, actor_id=actor_id, action_id=first_action
    )
    await _authorize(
        tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_id, request=first
    )
    async with await _api_client() as client:
        ok = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=first.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert ok.status_code == 200, ok.text

    await asyncio.sleep(0.02)
    second_action = str(uuid.uuid4())
    second = _admin_request(
        attempt_id=attempt_id,
        actor_id=actor_id,
        action_id=second_action,
        outcome="ADMIN_SETTLED",
    )
    await _authorize(
        tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_id, request=second
    )
    async with await _api_client() as client:
        non_unknown = await client.post(
            ADMIN_PATH.format(attempt=attempt_id),
            json=second.model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
    assert non_unknown.status_code == 409
    assert non_unknown.json()["code"] == "MODEL_CALL_LEASE_LOST"

    # Public probe settle API still rejects UNKNOWN + NOT_SENT.
    probe_attempt = uuid.uuid4()
    async with await _api_client() as client:
        reserved = await client.post(
            f"{PROBE_PATH}",
            json=ProbeCapacityRequest(
                probe_id=uuid.uuid4(),
                model_id=seed.model_id,
                credential_id=seed.credential_id,
                attempt_id=probe_attempt,
                deadline_at=future(300),
                reserved_tokens=50,
            ).model_dump(mode="json"),
            headers=_headers(tenant_id),
        )
        assert reserved.status_code == 200, reserved.text
        reservation_id = reserved.json()["data"]["reservation_id"]
        epoch = reserved.json()["data"]["epoch"]
        unknown = await client.post(
            f"{PROBE_PATH}/{reservation_id}/settle",
            json={"epoch": epoch, "outcome": "UNKNOWN"},
            headers=_headers(tenant_id),
        )
        assert unknown.status_code == 200, unknown.text
        assert unknown.json()["data"]["state"] == "UNKNOWN"
        not_sent = await client.post(
            f"{PROBE_PATH}/{reservation_id}/settle",
            json={"epoch": epoch, "outcome": "NOT_SENT"},
            headers=_headers(tenant_id),
        )
    assert not_sent.status_code == 409
    assert not_sent.json()["code"] == "MODEL_CALL_OUTCOME_UNKNOWN"
    probe_row = await _evidence(probe_attempt)
    assert probe_row is not None and probe_row.state == "UNKNOWN"


def _invalid_bodies(attempt_id: uuid.UUID, action_id: str) -> list[dict[str, Any]]:
    base = {"action_id": action_id, "outcome": "ADMIN_SETTLED"}
    return [
        {"action_id": action_id, "outcome": "SUCCEEDED"},
        {"action_id": action_id, "outcome": "ADMIN_SETTLED"},
        {**base, "admin_override": True},
        {"action_id": action_id, "outcome": "SUCCEEDED", "admin_override": True,
         "override_reason": "   ", "remote_completion": None},
        {"action_id": action_id, "outcome": "SUCCEEDED", "override_reason": "r",
         "remote_completion": {"kind": "PROVIDER_CONFIRMED", "reference": "ok",
                               "completed_at": datetime.now(UTC).isoformat()}},
        {"action_id": action_id, "outcome": "ADMIN_SETTLED", "admin_override": True,
         "override_reason": "r",
         "remote_completion": {"kind": "PROVIDER_CONFIRMED", "reference": "ok",
                               "completed_at": datetime.now(UTC).isoformat()}},
        {"action_id": action_id, "outcome": "NOT_SENT", "admin_override": True,
         "override_reason": "r", "usage": {"input_tokens": 1, "output_tokens": 1}},
        {"action_id": action_id, "outcome": "ADMIN_SETTLED", "admin_override": True,
         "override_reason": "r", "content": "leak"},
    ]


def test_admin_settlement_contract_rejects_missing_evidence_or_override() -> None:
    attempt_id = uuid.uuid4()
    for case in _invalid_bodies(attempt_id, str(uuid.uuid4())):
        with pytest.raises(ValidationError):
            ModelControlAdminSettlement.model_validate(case)


async def test_admin_settle_redis_failure_commits_pg_then_retry_releases_once() -> None:
    tenant_id, seed = await _seed(key_max=2)
    attempt_id, _ = await _seed_unknown(seed, tokens=100)
    actor_id, action_id = uuid.uuid4(), str(uuid.uuid4())
    usage = ModelTokenUsage(input_tokens=5, output_tokens=5)
    request = _admin_request(
        attempt_id=attempt_id, actor_id=actor_id, action_id=action_id, usage=usage
    )
    await _authorize(tenant_id=tenant_id, attempt_id=attempt_id, actor_id=actor_id, request=request)
    real_store = default_model_control_store()

    class _FailOnceStore:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.fail = True

        async def settle(self, *args: Any, **kwargs: Any) -> Any:
            if self.fail:
                self.fail = False
                raise ModelControlUnavailable("redis down")
            return await self._inner.settle(*args, **kwargs)

    service = ModelControlAdminService(
        get_session_factory, redis_store=_FailOnceStore(real_store)  # type: ignore[arg-type]
    )
    with pytest.raises(AppError) as failed:
        await service.settle_unknown(
            tenant_id=tenant_id, call_attempt_id=attempt_id, request=request
        )
    assert failed.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    row = await _evidence(attempt_id)
    assert row is not None and row.state == "SETTLED" and row.outcome == "ADMIN_SETTLED"
    lease = await default_model_control_store().get_lease_fields(tenant_id, attempt_id)
    assert lease is not None and lease["state"] == "UNKNOWN"
    assert int((await _cap_fields(tenant_id, seed))["inflight"]) == 1

    normal = ModelControlAdminService(get_session_factory)
    retried = await normal.settle_unknown(
        tenant_id=tenant_id, call_attempt_id=attempt_id, request=request
    )
    assert retried.released is True and retried.idempotent is True
    assert retried.settled_at == row.settled_at
    lease_after = await default_model_control_store().get_lease_fields(tenant_id, attempt_id)
    assert lease_after is not None and lease_after["state"] == "SETTLED"
    cap = await _cap_fields(tenant_id, seed)
    assert (int(cap["inflight"]), int(cap["req"]), int(cap["tokens"])) == (0, 0, 10)
    third = await normal.settle_unknown(
        tenant_id=tenant_id, call_attempt_id=attempt_id, request=request
    )
    assert third.released is False and third.idempotent is True


async def test_admin_settle_cross_tenant_auth_and_evidence_isolated() -> None:
    tenant_a, seed_a = await _seed(key_max=2)
    tenant_b, seed_b = await _seed(key_max=2)
    attempt_a, _ = await _seed_unknown(seed_a)
    actor_id, action_id = uuid.uuid4(), str(uuid.uuid4())
    request = _admin_request(attempt_id=attempt_a, actor_id=actor_id, action_id=action_id)
    # Authorize under tenant B for tenant A's attempt: auth fact exists but evidence is isolated.
    await _authorize(
        tenant_id=tenant_b, attempt_id=attempt_a, actor_id=actor_id, request=request
    )
    async with await _api_client() as client:
        response = await client.post(
            ADMIN_PATH.format(attempt=attempt_a),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_b),
        )
        wrong_tenant = await client.post(
            ADMIN_PATH.format(attempt=attempt_a),
            json=request.model_dump(mode="json"),
            headers=_headers(tenant_a),
        )
    assert response.status_code == 404 and response.json()["code"] == "COMMON_NOT_FOUND"
    assert wrong_tenant.status_code == 403
    row = await _evidence(attempt_a)
    assert row is not None and row.state == "UNKNOWN"
    lease = await default_model_control_store().get_lease_fields(tenant_a, attempt_a)
    assert lease is not None and lease["state"] == "UNKNOWN"
