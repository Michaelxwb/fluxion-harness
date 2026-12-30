"""B-02: strict DTOs and first-response replay through real PG constraints."""

import math
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from muad_agent_worker.application.submissions import (
    SubmissionEndpoint,
    TaskSubmissionService,
    submission_fingerprint,
)
from muad_agent_worker.infrastructure.models.task_submission import UNIQUE_SUBMISSION_INDEX
from muad_api import AppError, install_api_foundation
from muad_common.db_errors import is_unique_violation
from muad_contracts import CreateTaskRequest, enums
from muad_contracts.canonical import NonCanonicalJsonError, canonical_json
from muad_contracts.enums import CompletionMode, RunStatus
from muad_contracts.tool_runtime import ToolResultRequest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("RunStatus", "CREATED RUNNING WAITING_TOOL WAITING_INPUT COMPLETED FAILED CANCELLED"),
        ("CompletionMode", "JOIN DETACH"),
        ("TerminalStatus", "COMPLETED FAILED CANCELLED"),
        (
            "OperationStatus",
            "SUBMIT_PENDING SUBMITTED TASK_ACCEPTED RUNNING RESULT_RECEIVED MATERIALIZED "
            "COMPLETED FAILED CANCELLED LATE",
        ),
        ("ControlOutboxStatus", "PENDING SENT FAILED"),
        ("InboxMaterializationState", "PENDING RECEIVED MATERIALIZED LATE FAILED"),
        ("WaitReason", "SUBMISSION TASK_RESULT RESUME_READY"),
    ],
)
def test_b02_business_state_enums_are_pinned(kind: str, expected: str) -> None:
    assert {item.value for item in getattr(enums, kind)} == set(expected.split())


def _submission() -> dict:
    run_id = uuid4()
    return {
        "tenant_id": f"b02-{uuid4()}",
        "agent_id": uuid4(),
        "actor_user_id": uuid4(),
        "source_run_id": run_id,
        "task_type": "SKILL",
        "skill_id": uuid4(),
        "skill_artifact_id": uuid4(),
        "input": {"中文": "结果"},
        "execution_snapshot": {},
        "snapshot_hash": "sha256:" + "1" * 64,
        "idempotency_key": "b02-key",
        "runtime_operation": {
            "operation_id": uuid4(),
            "source_run_id": run_id,
            "source_tool_call_id": "call-1",
            "completion_mode": "JOIN",
        },
    }


def _result() -> dict:
    return {
        "schema_version": 1,
        "event_id": uuid4(),
        "operation_id": uuid4(),
        "task_id": uuid4(),
        "task_event_seq": 1,
        "owner": {"kind": "RUN", "run_id": str(uuid4())},
        "actor_user_id": uuid4(),
        "task_snapshot_hash": "sha256:" + "1" * 64,
        "terminal_status": "COMPLETED",
        "completed_at": datetime.now(UTC),
        "result": {"value": "真实结果"},
    }


def test_b02_canonical_json_is_injective_for_supported_values() -> None:
    assert canonical_json({"b": 2, "a": "中文"}) == '{"a":"中文","b":2}'
    for value in ({1: "x"}, (1, 2), date(2026, 1, 1), {"x": math.nan}, {"x": math.inf}):
        with pytest.raises(NonCanonicalJsonError):
            canonical_json(value)
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(NonCanonicalJsonError):
        canonical_json(cyclic)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, date(2026, 1, 1), object()])
def test_b02_free_json_dtos_reject_non_json_before_serialization(value: object) -> None:
    for field in ("input", "execution_snapshot"):
        payload = _submission()
        payload[field] = {"nested": [value]}
        with pytest.raises(ValidationError):
            CreateTaskRequest.model_validate(payload)
    payload = _result()
    payload["result"] = {"nested": [value]}
    with pytest.raises(ValidationError):
        ToolResultRequest.model_validate(payload)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
async def test_b02_invalid_wire_json_returns_422(literal: str) -> None:
    app = FastAPI()
    install_api_foundation(app)

    @app.post("/results")
    async def receive(payload: ToolResultRequest) -> dict:
        return payload.model_dump(mode="json")

    request = ToolResultRequest.model_validate(_result()).model_dump_json()
    request = request.replace('"真实结果"', literal)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        response = await client.post(
            "/results", content=request, headers={"Content-Type": "application/json"}
        )
    assert response.status_code == 422
    assert response.json()["code"] == "COMMON_VALIDATION_ERROR"


def test_b02_result_identity_shape_and_size_are_strict() -> None:
    assert RunStatus.WAITING_TOOL.value == "WAITING_TOOL"
    assert set(CompletionMode) == {CompletionMode.JOIN, CompletionMode.DETACH}
    for changes in (
        {"task_event_seq": 0},
        {"task_event_seq": True},
        {"schema_version": 2},
        {"completed_at": datetime(2026, 1, 1)},
        {"error_code": "unexpected"},
        {"result": {"value": "x" * (256 * 1024)}},
    ):
        with pytest.raises(ValidationError):
            ToolResultRequest.model_validate(_result() | changes)
    with pytest.raises(ValidationError):
        ToolResultRequest.model_validate(_result() | {"terminal_status": "FAILED"})
    payload = _submission()
    payload["runtime_operation"]["source_run_id"] = uuid4()
    with pytest.raises(ValidationError):
        CreateTaskRequest.model_validate(payload)


def _fingerprint(request: CreateTaskRequest) -> str:
    """命令指纹的唯一口径：endpoint + tenant + actor + 动作载荷（scheduled-task-v2 TASK-003）。"""
    return submission_fingerprint(
        endpoint=SubmissionEndpoint.TASKS,
        tenant_id=request.tenant_id,
        actor_user_id=request.actor_user_id,
        action=request,
    )


async def test_b02_pg_replay_conflicts_and_unique_scope(async_tool_database) -> None:
    request = CreateTaskRequest.model_validate(_submission())
    fingerprint = _fingerprint(request)
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    async with factory() as session:
        service = TaskSubmissionService(session)
        first = await service.record_in(
            tenant_id=request.tenant_id,
            idempotency_key=request.idempotency_key,
            endpoint=SubmissionEndpoint.TASKS,
            actor_user_id=request.actor_user_id,
            request_fingerprint=fingerprint,
            response={"task_id": str(uuid4()), "status": "QUEUED"},
        )
        await session.commit()
        replay = await service.find_replay(
            tenant_id=request.tenant_id,
            idempotency_key=request.idempotency_key,
            endpoint=SubmissionEndpoint.TASKS,
            fingerprint=fingerprint,
        )
        assert replay.response_json == first.response_json
        await _check_replay_scope(service, request, fingerprint)
        await _check_receipt_collision(session, service, request)


async def _check_replay_scope(
    service: TaskSubmissionService, request: CreateTaskRequest, fingerprint: str,
) -> None:
    for field, value in (
        ("actor_user_id", uuid4()),
        ("input", {"different": True}),
        ("snapshot_hash", "sha256:" + "2" * 64),
    ):
        changed = request.model_copy(update={field: value})
        with pytest.raises(AppError, match="IDEMPOTENCY_MISMATCH"):
            await service.find_replay(
                tenant_id=request.tenant_id,
                idempotency_key=request.idempotency_key,
                endpoint=SubmissionEndpoint.TASKS,
                fingerprint=_fingerprint(changed),
            )
    changed = request.model_copy(deep=True)
    changed.runtime_operation.completion_mode = CompletionMode.DETACH
    with pytest.raises(AppError, match="IDEMPOTENCY_MISMATCH"):
        await service.find_replay(
            tenant_id=request.tenant_id,
            idempotency_key=request.idempotency_key,
            endpoint=SubmissionEndpoint.TASKS,
            fingerprint=_fingerprint(changed),
        )
    for tenant, endpoint in (
        ("other", SubmissionEndpoint.TASKS),
        (request.tenant_id, SubmissionEndpoint.EXECUTION_CANCEL),
    ):
        assert (
            await service.find_replay(
                tenant_id=tenant,
                idempotency_key=request.idempotency_key,
                endpoint=endpoint,
                fingerprint=fingerprint,
            )
            is None
        )
        assert (
            submission_fingerprint(
                endpoint=endpoint,
                tenant_id=tenant,
                actor_user_id=request.actor_user_id,
                action=request,
            )
            != fingerprint
        )


async def _check_receipt_collision(
    session: AsyncSession, service: TaskSubmissionService, request: CreateTaskRequest,
) -> None:
    # 创建入口对执行和回执共用一个保存点。冲突后回滚，再按指纹核实首次回执。
    conflict = _fingerprint(request.model_copy(update={"input": {"x": 1}}))
    with pytest.raises(IntegrityError) as caught:
        async with session.begin_nested():
            await service.record_in(
                tenant_id=request.tenant_id,
                idempotency_key=request.idempotency_key,
                endpoint=SubmissionEndpoint.TASKS,
                actor_user_id=request.actor_user_id,
                request_fingerprint=conflict,
                response={"wrong": True},
            )
    assert is_unique_violation(caught.value, UNIQUE_SUBMISSION_INDEX)
    with pytest.raises(AppError, match="IDEMPOTENCY_MISMATCH"):
        await service.find_replay(
            tenant_id=request.tenant_id,
            idempotency_key=request.idempotency_key,
            endpoint=SubmissionEndpoint.TASKS,
            fingerprint=conflict,
        )
