"""TASK-007: API-17/29 on real PG + Redis with routing budget and frozen Task actor."""

from __future__ import annotations

import asyncio
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from muad_agent_runtime.api.model_capacity import ProbeCapacityPort
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_agent_runtime.main import app as runtime_app
from muad_contracts import (
    FrozenMember,
    TaskCallSettlement,
    TaskCapacityOwner,
    TaskCapacityReservationRequest,
    TaskLeaseRenewal,
)
from muad_contracts.model_control import ReservationRouting
from muad_contracts.model_pool import (
    ProbeCapacityRequest,
    ProbeLeaseRenewal,
    RemoteCompletionProof,
    RunCallOwner,
)
from sqlalchemy import text

from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    insert_execution,
    ready_control,
    seed_member,
    seed_model,
    seed_quota_group,
)
from tests.internal_service import TOKEN

pytestmark = pytest.mark.integration
PROBE_PATH = "/internal/model-capacity/reservations"
TASK_PATH = "/internal/model-capacity/task-reservations"


@asynccontextmanager
async def _serve(app: Any) -> AsyncIterator[str]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
        listener.close()


@pytest.fixture
async def api_client() -> AsyncIterator[httpx.AsyncClient]:
    async with _serve(runtime_app) as url, httpx.AsyncClient(base_url=url, timeout=20.0) as client:
        yield client


async def _seed(*, key_max: int = 2, group_max: int | None = None) -> tuple[str, MemberSeed]:
    tenant_id = f"api-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    group_id = None
    if group_max is not None:
        group_id = await seed_quota_group(tenant_id, max_inflight=group_max)
    seed = await seed_member(
        tenant_id, model_id, max_inflight=key_max, quota_group_id=group_id
    )
    await ready_control(tenant_id)
    return tenant_id, seed


def _headers(tenant_id: str, *, actor: uuid.UUID | None = None,
             token: str | None = TOKEN) -> dict[str, str]:
    headers = {"X-Tenant-Id": tenant_id}
    if token is not None:
        headers["X-Internal-Service"] = token
    if actor is not None:
        headers["X-Actor-User-Id"] = str(actor)
    return headers


def _probe_body(seed: MemberSeed, *, attempt: uuid.UUID | None = None,
                deadline: datetime | None = None, tokens: int = 64) -> dict[str, Any]:
    return ProbeCapacityRequest(
        probe_id=uuid.uuid4(),
        model_id=seed.model_id,
        credential_id=seed.credential_id,
        attempt_id=attempt or uuid.uuid4(),
        deadline_at=deadline or future(180),
        reserved_tokens=tokens,
    ).model_dump(mode="json")


def _task_body(seed: MemberSeed, execution_id: uuid.UUID, *,
               attempt: uuid.UUID | None = None,
               deadline: datetime | None = None) -> dict[str, Any]:
    return TaskCapacityReservationRequest(
        call_attempt_id=attempt or uuid.uuid4(),
        model_id=seed.model_id,
        members=(FrozenMember(
            deployment_id=seed.deployment_id, credential_id=seed.credential_id, revision=1,
        ),),
        owner=TaskCapacityOwner(task_execution_id=execution_id),
        deadline_at=deadline or future(180),
        reserved_tokens=32,
    ).model_dump(mode="json")


async def _evidence(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


async def _run_reserve(tenant_id: str, seed: MemberSeed, *, key_max: int = 1):
    model_id = seed.model_id
    run_id = uuid.uuid4()
    try:
        service = ModelCapacityService(get_session_factory)
        return await service.reserve(
            tenant_id=tenant_id,
            lease_owner="rt-api",
            request=__import__(
                "muad_contracts.model_pool", fromlist=["ModelCapacityReservationRequest"]
            ).ModelCapacityReservationRequest(
                call_attempt_id=uuid.uuid4(),
                model_id=model_id,
                deployment_id=seed.deployment_id,
                credential_id=seed.credential_id,
                credential_revision=1,
                key_resource_id=seed.key_resource_id,
                quota_group_id=seed.quota_group_id,
                owner=RunCallOwner(run_id=run_id),
                workload="INTERACTIVE",
                deadline_at=future(),
                reserved_tokens=16,
            ),
        )
    finally:
        del key_max


async def test_probe_api_reserve_renew_settle_and_evidence(api_client: httpx.AsyncClient) -> None:
    tenant_id, seed = await _seed(key_max=1, group_max=1)
    body = _probe_body(seed)
    attempt_id = uuid.UUID(body["attempt_id"])
    resp = await api_client.post(PROBE_PATH, headers=_headers(tenant_id), json=body)
    assert resp.status_code == 200, resp.text
    grant = resp.json()["data"]
    assert set(grant) == {"reservation_id", "epoch", "lease_until"}
    assert seed.api_key not in resp.text
    evidence = await _evidence(attempt_id)
    assert evidence is not None
    assert evidence.owner_type == "PROBE" and evidence.workload == "PROBE"
    assert evidence.task_actor_user_id is None
    assert evidence.state == "ACTIVE"

    # same attempt with a different frozen target/owner is fenced
    changed = {**body, "probe_id": str(uuid.uuid4())}
    fenced = await api_client.post(PROBE_PATH, headers=_headers(tenant_id), json=changed)
    assert fenced.status_code == 409 and fenced.json()["code"] == "MODEL_CALL_LEASE_LOST"

    # main path shares the physical capacity and is blocked while probe holds it
    with pytest.raises(Exception) as blocked:
        await _run_reserve(tenant_id, seed)
    assert getattr(blocked.value, "code", None) == "MODEL_CAPACITY_UNAVAILABLE"

    renewed = await api_client.post(
        f"{PROBE_PATH}/{grant['reservation_id']}/renew",
        headers=_headers(tenant_id),
        json=ProbeLeaseRenewal(epoch=1, deadline_at=future(180)).model_dump(mode="json"),
    )
    assert renewed.status_code == 200, renewed.text
    assert datetime.fromisoformat(renewed.json()["data"]["lease_until"]) > datetime.fromisoformat(
        grant["lease_until"]
    )
    stale = await api_client.post(
        f"{PROBE_PATH}/{grant['reservation_id']}/renew",
        headers=_headers(tenant_id),
        json=ProbeLeaseRenewal(epoch=2, deadline_at=future(180)).model_dump(mode="json"),
    )
    assert stale.status_code == 409 and stale.json()["code"] == "MODEL_CALL_LEASE_LOST"

    # FAILED without proof keeps UNKNOWN capacity; UNKNOWN + NOT_SENT is rejected
    unknown = await api_client.post(
        f"{PROBE_PATH}/{grant['reservation_id']}/settle",
        headers=_headers(tenant_id),
        json={"epoch": 1, "outcome": "FAILED"},
    )
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["data"] == {
        "reservation_id": grant["reservation_id"],
        "state": "UNKNOWN",
        "released": False,
    }
    assert (await _evidence(attempt_id)).state == "UNKNOWN"
    unsafe = await api_client.post(
        f"{PROBE_PATH}/{grant['reservation_id']}/settle",
        headers=_headers(tenant_id),
        json={"epoch": 1, "outcome": "NOT_SENT"},
    )
    assert unsafe.status_code == 409 and unsafe.json()["code"] == "MODEL_CALL_OUTCOME_UNKNOWN"
    assert (await _evidence(attempt_id)).state == "UNKNOWN"

    proof = RemoteCompletionProof(
        kind="SERVER_HARD_TIMEOUT", reference="probe-hard-timeout", completed_at=datetime.now(UTC)
    )
    settled = await api_client.post(
        f"{PROBE_PATH}/{grant['reservation_id']}/settle",
        headers=_headers(tenant_id),
        json={
            "epoch": 1,
            "outcome": "FAILED",
            "remote_completion": proof.model_dump(mode="json"),
        },
    )
    assert settled.status_code == 200, settled.text
    assert settled.json()["data"] == {
        "reservation_id": grant["reservation_id"],
        "state": "SETTLED",
        "released": True,
    }
    assert (await _evidence(attempt_id)).state == "SETTLED"
    repeat = await api_client.post(
        f"{PROBE_PATH}/{grant['reservation_id']}/settle",
        headers=_headers(tenant_id),
        json={
            "epoch": 1,
            "outcome": "FAILED",
            "remote_completion": proof.model_dump(mode="json"),
        },
    )
    assert repeat.status_code == 200 and repeat.json()["data"]["released"] is False

    # second attempt succeeds with usage; release unblocks main path
    second_body = _probe_body(seed)
    second = await api_client.post(PROBE_PATH, headers=_headers(tenant_id), json=second_body)
    assert second.status_code == 200, second.text
    second_grant = second.json()["data"]
    ok_proof = RemoteCompletionProof(
        kind="PROVIDER_CONFIRMED", reference="probe-ok", completed_at=datetime.now(UTC)
    )
    done = await api_client.post(
        f"{PROBE_PATH}/{second_grant['reservation_id']}/settle",
        headers=_headers(tenant_id),
        json={
            "epoch": 1,
            "outcome": "SUCCEEDED",
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "remote_completion": ok_proof.model_dump(mode="json"),
        },
    )
    assert done.status_code == 200 and done.json()["data"]["state"] == "SETTLED"


async def test_probe_and_task_ports_are_isolated_and_gated(
    api_client: httpx.AsyncClient,
) -> None:
    tenant_id, seed = await _seed(key_max=2)
    actor = uuid.uuid4()
    execution_id = await insert_execution(tenant_id, actor_user_id=actor)

    no_identity = await api_client.post(
        PROBE_PATH, headers={"X-Tenant-Id": tenant_id}, json=_probe_body(seed)
    )
    assert no_identity.status_code == 403

    task_resp = await api_client.post(
        TASK_PATH,
        headers=_headers(tenant_id, actor=actor),
        json=_task_body(seed, execution_id),
    )
    assert task_resp.status_code == 200, task_resp.text
    task_grant = task_resp.json()["data"]

    probe_resp = await api_client.post(PROBE_PATH, headers=_headers(tenant_id), json=_probe_body(seed))
    assert probe_resp.status_code == 200, probe_resp.text
    probe_grant = probe_resp.json()["data"]

    # Probe port cannot renew/settle a Task reservation
    for suffix, payload in (
        ("renew", ProbeLeaseRenewal(epoch=1, deadline_at=future()).model_dump(mode="json")),
        ("settle", {"epoch": 1, "outcome": "NOT_SENT"}),
    ):
        resp = await api_client.post(
            f"{PROBE_PATH}/{task_grant['reservation_id']}/{suffix}",
            headers=_headers(tenant_id),
            json=payload,
        )
        assert resp.status_code == 404
    # Task port cannot settle a Probe reservation
    resp = await api_client.post(
        f"{TASK_PATH}/{probe_grant['reservation_id']}/settle",
        headers=_headers(tenant_id, actor=actor),
        json=TaskCallSettlement(epoch=1, outcome="NOT_SENT").model_dump(mode="json"),
    )
    assert resp.status_code == 404
    assert (await _evidence(uuid.UUID(_task_body(seed, execution_id)["call_attempt_id"]))) is None


async def test_task_api_actor_frozen_and_terminal_semantics(api_client: httpx.AsyncClient) -> None:
    tenant_id, seed = await _seed(key_max=2)
    actor, other = uuid.uuid4(), uuid.uuid4()
    execution_id = await insert_execution(tenant_id, actor_user_id=actor)
    attempt_id = uuid.uuid4()
    body = _task_body(seed, execution_id, attempt=attempt_id)

    # wrong actor on reserve is rejected before evidence/capacity creation
    wrong_actor = await api_client.post(
        TASK_PATH, headers=_headers(tenant_id, actor=other), json=body
    )
    assert wrong_actor.status_code == 403 and wrong_actor.json()["code"] == "TASK_ACCESS_DENIED"
    assert (await _evidence(attempt_id)) is None
    cross_tenant = await api_client.post(
        TASK_PATH,
        headers=_headers(f"other-{uuid.uuid4().hex[:8]}", actor=actor),
        json=body,
    )
    assert cross_tenant.status_code == 404

    granted = await api_client.post(
        TASK_PATH, headers=_headers(tenant_id, actor=actor), json=body
    )
    assert granted.status_code == 200, granted.text
    grant = granted.json()["data"]
    evidence = await _evidence(attempt_id)
    assert evidence is not None
    assert evidence.owner_type == "TASK" and evidence.owner_id == execution_id
    assert evidence.task_actor_user_id == actor and evidence.workload == "BACKGROUND"

    # target revision drift is rejected
    drift_seed = await seed_member(tenant_id, seed.model_id, max_inflight=2)
    async with get_session_factory()() as session:
        await session.execute(
            text("UPDATE control.model_credential SET revision = 2 WHERE id = :id"),
            {"id": drift_seed.credential_id},
        )
        await session.commit()
    stale = await api_client.post(
        TASK_PATH,
        headers=_headers(tenant_id, actor=actor),
        json=_task_body(drift_seed, await insert_execution(tenant_id, actor_user_id=actor)),
    )
    assert stale.status_code == 409 and stale.json()["code"] == "MODEL_CREDENTIAL_CHANGED"

    # wrong actor on renew/settle is rejected and leaves evidence unchanged
    wrong_renew = await api_client.post(
        f"{TASK_PATH}/{grant['reservation_id']}/renew",
        headers=_headers(tenant_id, actor=other),
        json=TaskLeaseRenewal(epoch=1, deadline_at=future()).model_dump(mode="json"),
    )
    assert wrong_renew.status_code == 403
    wrong_settle = await api_client.post(
        f"{TASK_PATH}/{grant['reservation_id']}/settle",
        headers=_headers(tenant_id, actor=other),
        json={"epoch": 1, "outcome": "NOT_SENT"},
    )
    assert wrong_settle.status_code == 403
    assert (await _evidence(attempt_id)).state == "ACTIVE"

    renewed = await api_client.post(
        f"{TASK_PATH}/{grant['reservation_id']}/renew",
        headers=_headers(tenant_id, actor=actor),
        json=TaskLeaseRenewal(epoch=1, deadline_at=future(240)).model_dump(mode="json"),
    )
    assert renewed.status_code == 200, renewed.text

    # terminal Task rejects new reserve but existing lease still renews/settles with frozen actor
    async with get_session_factory()() as session:
        await session.execute(
            text("UPDATE task.task_execution SET status = 'COMPLETED' WHERE id = :id"),
            {"id": execution_id},
        )
        await session.commit()
    new_body = _task_body(seed, execution_id)
    terminal = await api_client.post(
        TASK_PATH, headers=_headers(tenant_id, actor=actor), json=new_body
    )
    assert terminal.status_code == 404
    assert (await _evidence(uuid.UUID(new_body["call_attempt_id"]))) is None

    still_renews = await api_client.post(
        f"{TASK_PATH}/{grant['reservation_id']}/renew",
        headers=_headers(tenant_id, actor=actor),
        json=TaskLeaseRenewal(epoch=1, deadline_at=future(240)).model_dump(mode="json"),
    )
    assert still_renews.status_code == 200, still_renews.text
    settled = await api_client.post(
        f"{TASK_PATH}/{grant['reservation_id']}/settle",
        headers=_headers(tenant_id, actor=actor),
        json={"epoch": 1, "outcome": "NOT_SENT"},
    )
    assert settled.status_code == 200, settled.text
    assert settled.json()["data"]["state"] == "SETTLED"
    assert settled.json()["data"]["released"] is True

    # soft deletion also rejects reserve
    execution_2 = await insert_execution(tenant_id, actor_user_id=actor)
    async with get_session_factory()() as session:
        await session.execute(
            text("UPDATE task.task_execution SET is_deleted = true WHERE id = :id"),
            {"id": execution_2},
        )
        await session.commit()
    soft = await api_client.post(
        TASK_PATH,
        headers=_headers(tenant_id, actor=actor),
        json=_task_body(seed, execution_2),
    )
    assert soft.status_code == 404


class _CountingStore(type(default_model_control_store())):
    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.get_routing_calls = 0
        self.lua_calls: list[str] = []

    async def get_routing(self, tenant_id: str, reservation_id: uuid.UUID) -> ReservationRouting | None:
        self.get_routing_calls += 1
        return await super().get_routing(tenant_id, reservation_id)

    async def _call(self, name: str, keys: Any, payload: Any) -> dict[str, Any]:
        self.lua_calls.append(name)
        return await super()._call(name, keys, payload)


async def test_api_renew_settle_rtt_and_internal_context_single_lua() -> None:
    tenant_id, seed = await _seed(key_max=2)
    real = default_model_control_store()
    counting = _CountingStore(real._client)  # noqa: SLF001 - test seam
    service = ModelCapacityService(get_session_factory, redis_store=counting)
    reservation = await service.reserve_probe(
        tenant_id=tenant_id,
        probe_id=uuid.uuid4(),
        model_id=seed.model_id,
        credential_id=seed.credential_id,
        call_attempt_id=uuid.uuid4(),
        deadline_at=future(180),
        reserved_tokens=32,
    )
    assert counting.lua_calls == ["RESERVE"]

    port = ProbeCapacityPort(None, service)  # type: ignore[arg-type]
    renew = await port.renew(
        tenant_id=tenant_id,
        reservation_id=reservation.reservation_id,
        body=ProbeLeaseRenewal(epoch=1, deadline_at=future(180)),
    )
    assert renew.reservation_id == reservation.reservation_id
    assert renew.epoch == 1
    assert counting.get_routing_calls == 1
    assert counting.lua_calls == ["RESERVE", "RENEW"]

    # internal allocation context (routing already present) is exactly one Lua, zero routing gets
    renewal = await service.renew(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=1,
        lease_owner="console-probe",
        routing=reservation.routing,
    )
    assert renewal.lease_until >= reservation.lease_until
    assert counting.get_routing_calls == 1
    assert counting.lua_calls == ["RESERVE", "RENEW", "RENEW"]

    from muad_contracts.model_pool import ProbeCallSettlement

    release = await port.settle(
        tenant_id=tenant_id,
        reservation_id=reservation.reservation_id,
        body=ProbeCallSettlement(epoch=1, outcome="NOT_SENT"),
    )
    assert release.state == "SETTLED" and release.released is True
    assert counting.get_routing_calls == 2
    assert counting.lua_calls == ["RESERVE", "RENEW", "RENEW", "SETTLE"]


async def test_task_reserve_skips_whole_small_group_and_accounts_only_selected_key(
    api_client: httpx.AsyncClient,
) -> None:
    tenant = f"api-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant)
    small = await seed_quota_group(tenant, max_inflight=5, tpm=3191)
    fits = await seed_quota_group(tenant, max_inflight=5, tpm=3192)
    seeds = [await seed_member(tenant, model_id, quota_group_id=group) for group in (small, small, fits)]
    await ready_control(tenant)
    actor = uuid.uuid4()
    execution = await insert_execution(tenant, actor_user_id=actor)
    headers = _headers(tenant, actor=actor)
    body = _task_body(seeds[0], execution)
    body["members"] = [_task_body(seed, execution)["members"][0] for seed in seeds[:2]]
    body["reserved_tokens"] = 3192
    denied = await api_client.post(TASK_PATH, headers=headers, json=body)
    assert denied.status_code == 503
    assert denied.json()["data"]["reason"] == "REQUEST_TOO_LARGE"
    assert await _evidence(uuid.UUID(body["call_attempt_id"])) is None
    body["members"].extend(_task_body(seeds[2], execution)["members"])
    granted = await api_client.post(TASK_PATH, headers=headers, json=body)
    assert granted.status_code == 200
    assert granted.json()["data"]["member_index"] == 2
    record = await _evidence(uuid.UUID(body["call_attempt_id"]))
    assert record is not None and record.key_resource_id == seeds[2].key_resource_id
    assert record.quota_group_id == fits and record.reserved_tokens == 3192
