"""[B-105] Run 创建/Resume 提交幂等（真实 PostgreSQL run_submission partial unique）。

测试直接驱动 RunService.start/提交路径的幂等层（run_submission 表），
验证同键同指纹重放、异指纹冲突、回滚无半成品。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.run_submission import (
    ENDPOINT_CANCEL_ACTIVE,
    ENDPOINT_CREATE_CONVERSATION,
    ENDPOINT_CREATE_RUN,
    SUBMISSION_REJECTED,
    RunSubmissionService,
    stop_submission_id,
    submission_fingerprint,
)
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Conversation,
    RunRecord,
    RunSubmission,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode

from tests.sql_capture import capture_sql

TENANT = f"idem-{uuid.uuid4()}"
USER = uuid.uuid4()
AGENT = uuid.uuid4()


@pytest.fixture(autouse=True)
async def _cleanup():
    yield
    async with get_session_factory()() as session:
        events = (
            await session.execute(
                sa.select(RunSubmission).where(RunSubmission.tenant_id == TENANT)
            )
        ).scalars().all()
        run_ids = [row.run_id for row in events if row.run_id]
        conv_ids = [row.conversation_id for row in events if row.conversation_id]
        await session.execute(
            RunSubmission.__table__.delete().where(RunSubmission.tenant_id == TENANT)
        )
        for rid in run_ids:
            await session.execute(RunRecord.__table__.delete().where(RunRecord.id == rid))
        for cid in set(conv_ids):
            await session.execute(
                Conversation.__table__.delete().where(Conversation.id == cid)
            )
        await session.commit()


async def _seed_run() -> tuple[uuid.UUID, uuid.UUID]:
    conv_id, run_id = uuid.uuid4(), uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=conv_id,
                tenant_id=TENANT,
                user_id=USER,
                agent_id=AGENT,
                status="ACTIVE",
                last_seq=3,
            )
        )
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=TENANT,
                conversation_id=conv_id,
                user_id=USER,
                agent_id=AGENT,
                status="RUNNING",
                input_text="hi",
                trace_id=uuid.uuid4().hex,
                cancel_requested=False,
            )
        )
        await session.commit()
    return run_id, conv_id


async def test_b105_same_key_same_fingerprint_replays_record() -> None:
    """[B-105] 同 key 同指纹：命中已提交记录（不创建新 Run）。"""
    run_id, conv_id = await _seed_run()
    service = RunSubmissionService(get_session_factory)
    key = f"idem-{uuid.uuid4()}"
    fingerprint = submission_fingerprint(key_payload={"text": "hello"}, message_id=None)

    recorded = await service.record_submission(
        tenant_id=TENANT,
        idempotency_key=key,
        endpoint="create-run",
        actor_user_id=USER,
        run_id=run_id,
        conversation_id=conv_id,
        request_fingerprint=fingerprint,
        first_seq=1,
        last_seq=3,
    )
    assert recorded["run_id"] == str(run_id)

    replay = await service.find_replay(
        tenant_id=TENANT, idempotency_key=key, endpoint="create-run", fingerprint=fingerprint
    )
    assert replay is not None
    assert replay["run_id"] == str(run_id)
    assert replay["last_seq"] == 3

    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                sa.select(sa.func.count()).select_from(RunSubmission).where(
                    RunSubmission.tenant_id == TENANT
                )
            )
        ).scalar()
        assert rows == 1  # 只有一条提交记录


async def test_b105_same_key_different_fingerprint_conflict() -> None:
    """[B-105] 同 key 异指纹 → IDEMPOTENCY_MISMATCH。"""
    from muad_api import AppError
    from muad_api.error_codes import ErrorCode

    run_id, conv_id = await _seed_run()
    service = RunSubmissionService(get_session_factory)
    key = f"idem-{uuid.uuid4()}"
    await service.record_submission(
        tenant_id=TENANT,
        idempotency_key=key,
        endpoint="create-run",
        actor_user_id=USER,
        run_id=run_id,
        conversation_id=conv_id,
        request_fingerprint=submission_fingerprint(key_payload={"text": "hello"}, message_id=None),
        first_seq=1,
        last_seq=2,
    )

    different = submission_fingerprint(key_payload={"text": "changed"}, message_id=None)
    with pytest.raises(AppError) as exc:
        await service.find_replay(
            tenant_id=TENANT, idempotency_key=key, endpoint="create-run", fingerprint=different
        )
    assert exc.value.code == ErrorCode.IDEMPOTENCY_MISMATCH


async def test_b105_resume_submission_scoped_by_run() -> None:
    """[B-105] resume 提交指纹包含 run_id/input：两次回复不合并。"""
    run_id, conv_id = await _seed_run()
    service = RunSubmissionService(get_session_factory)

    key = f"resume-{uuid.uuid4()}"
    fp_a = submission_fingerprint(run_id=run_id, key_payload={"text": "answer one"}, message_id=None)
    await service.record_submission(
        tenant_id=TENANT,
        idempotency_key=key,
        endpoint="resume-run",
        actor_user_id=USER,
        run_id=run_id,
        conversation_id=conv_id,
        request_fingerprint=fp_a,
        first_seq=4,
        last_seq=6,
    )

    fp_b = submission_fingerprint(run_id=run_id, key_payload={"text": "answer two"}, message_id=None)
    assert fp_a != fp_b  # 不同输入指纹不同 → 新 submission，不重放


async def test_b01_http_create_run_replays_and_rejects_mismatch(
    client: Any,
    tenant: Any,
) -> None:
    """[B-01] HTTP 层：同 key 同指纹重放原 SSE 事件；异指纹 IDEMPOTENCY_MISMATCH。"""
    import uuid as uuid_module

    from agent_runtime.conftest import parse_sse

    payload = {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {
            "type": "WECOM",
            "entry_id": str(uuid_module.uuid4()),
            "bot_id": "bot-1",
        },
        "message": {"id": f"msg-{uuid_module.uuid4()}", "type": "text", "text": "idem"},
    }
    headers = {"X-Tenant-Id": tenant.tenant_id, "Idempotency-Key": f"k-{uuid_module.uuid4()}"}

    verify = {**headers, "Prefer": "replay-only"}
    missing = await client.post("/v1/runs", json=payload, headers=verify)
    assert missing.status_code == 204
    assert not missing.content
    first = await client.post("/v1/runs", json=payload, headers=headers)
    assert first.status_code == 200

    first_events = parse_sse(first.text)
    checked = await client.post("/v1/runs", json=payload, headers=verify)
    assert checked.status_code == 200
    assert parse_sse(checked.text) == first_events
    replay = await client.post("/v1/runs", json=payload, headers=headers)
    assert replay.status_code == 200
    replay_events = parse_sse(replay.text)
    assert [(e["seq"], e["type"]) for e in replay_events] == [
        (e["seq"], e["type"]) for e in first_events
    ]

    changed = {**payload, "message": {**payload["message"], "text": "changed"}}
    conflict = await client.post("/v1/runs", json=changed, headers=verify)
    assert conflict.status_code == 409
    mismatch = await client.post("/v1/runs", json=changed, headers=headers)
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "IDEMPOTENCY_MISMATCH"


def test_fingerprint_rejects_non_finite_numbers() -> None:
    """非严格 JSON 的载荷在**请求边界**就被拒（`muad_contracts.canonical`）。

    Python 的 `json` 默认既接受也生成 `NaN`/`Infinity`，而 `json.dumps` 会把不同的 NaN 都写成
    `NaN`——两份语义不同的载荷会命中同一个指纹；写进 jsonb 也会被 PostgreSQL 直接拒。
    """
    with pytest.raises(AppError) as excinfo:
        submission_fingerprint(endpoint="create-run", key_payload={"threshold": float("nan")})

    assert excinfo.value.code == str(ErrorCode.COMMON_VALIDATION_ERROR)


@pytest.mark.integration
async def test_replay_uses_live_receipt_for_exact_tenant_key_and_endpoint() -> None:
    service = RunSubmissionService(get_session_factory)
    run_id, conversation_id = await _seed_run()
    identity = dict(tenant_id=TENANT, idempotency_key=uuid.uuid4().hex, endpoint=ENDPOINT_CREATE_RUN)
    fingerprint = submission_fingerprint(endpoint=ENDPOINT_CREATE_RUN, key_payload={"tenant_id": TENANT})
    async with get_session_factory()() as session:
        async def record() -> RunSubmission:
            return await service.record_in(
                session, **identity, actor_user_id=USER, run_id=run_id,
                conversation_id=conversation_id, request_fingerprint=fingerprint,
            )

        old = await record()
        old.is_deleted = True
        await session.flush()
        with capture_sql(get_engine(), "FROM runtime.run_submission") as reads:
            assert await service.find_replay_in(session, **identity, fingerprint=fingerprint) is None
            live = await record()
            assert live.id != old.id
            assert await service.find_replay_in(session, **identity, fingerprint=fingerprint) is live
            for other in (
                {"tenant_id": f"{TENANT}-other"},
                {"endpoint": ENDPOINT_CREATE_CONVERSATION},
                {"idempotency_key": uuid.uuid4().hex},
            ):
                replay = await service.find_replay_in(session, **(identity | other), fingerprint=fingerprint)
                assert replay is None
        assert len(reads) == 5
        assert all("run_submission.is_deleted = false" in sql.lower() for sql in reads)
        await session.commit()


@pytest.mark.integration
async def test_stop_replay_uses_original_id_even_for_deleted_decision() -> None:
    service = RunSubmissionService(get_session_factory)
    key = uuid.uuid4().hex
    fingerprint = submission_fingerprint(
        endpoint=ENDPOINT_CANCEL_ACTIVE, message_id=key, key_payload={"tenant_id": TENANT},
    )
    decision = RunSubmission(
        id=stop_submission_id(key), tenant_id=TENANT, actor_user_id=USER, idempotency_key=key,
        endpoint=ENDPOINT_CANCEL_ACTIVE, request_fingerprint=fingerprint, is_deleted=True,
        status=SUBMISSION_REJECTED, response_status=404, terminal_result_json={"code": "NO_ACTIVE_RUN"},
    )
    async with get_session_factory()() as session:
        session.add(decision)
        await session.flush()
        with capture_sql(get_engine()) as reads:
            replay = await service.find_replay_in(
                session, tenant_id=TENANT, idempotency_key=key,
                endpoint=ENDPOINT_CANCEL_ACTIVE, fingerprint=fingerprint,
            )
        assert replay is decision and replay.is_deleted
        [sql] = reads
        where = sql.lower().partition("where ")[2]
        assert "run_submission.id =" in where and "run_submission.is_deleted" not in where
