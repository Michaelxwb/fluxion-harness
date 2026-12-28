"""ASYNC Skill preflight: contract and parameter errors never create an operation."""

from __future__ import annotations

import uuid

import pytest
from muad_agent_core.tools import ToolError
from muad_agent_runtime.application.async_tools.operations import reserve_operation
from muad_agent_runtime.application.skill_invocation_guard import (
    SkillContractError,
    guard_skill_invocation,
)
from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox, ToolOperation
from muad_contracts import (
    CompletionMode,
    ResolvedAgent,
    ResolveDefinitionResponse,
    ResolvedModel,
    ResolvedSkill,
    SkillExecutionMode,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.async_tool_submissions import seed_submission

CONTRACT = {
    "version": 1,
    "invocation": "stdin",
    "schema": {
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "count": {"type": "integer"},
            "mode": {"type": "string", "enum": ["A", "B"]},
        },
        "required": ["message"],
        "additionalProperties": False,
    },
}


def _skill(frontmatter: dict[str, object]) -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="preflight",
        name="Preflight",
        description="",
        version="1",
        checksum="sha256:" + "a" * 64,
        storage_key="skills/preflight.zip",
        execution_mode=SkillExecutionMode.ASYNC,
        frontmatter=frontmatter,
        source="ADMIN",
        risk_level="normal",
    )


async def _seeded(factory, frontmatter: dict[str, object]):
    skill = _skill(frontmatter)
    resolved = ResolveDefinitionResponse(
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="agent", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(), revision=1, model_id="probe", base_url="http://model.invalid", params={}
        ),
        skills=[skill],
        mcp_servers=[],
    )
    context, seeded_skill, _run = await seed_submission(factory, resolved=resolved)
    return context, seeded_skill


async def _operation_count(factory) -> int:
    async with factory() as session:
        return int(await session.scalar(select(func.count()).select_from(ToolOperation)) or 0)


def test_guard_rejects_a_missing_or_invalid_contract() -> None:
    with pytest.raises(SkillContractError) as missing:
        guard_skill_invocation({}, input_data={}, argv=())
    assert missing.value.reason == "CONTRACT_MISSING"
    assert missing.value.retryable is False

    with pytest.raises(SkillContractError) as invalid:
        guard_skill_invocation(
            {"invocation_contract": {"version": 1, "invocation": "pipe", "schema": {}}},
            input_data={},
            argv=(),
        )
    assert invalid.value.reason == "CONTRACT_INVALID"
    assert invalid.value.retryable is False


@pytest.mark.parametrize(
    ("inputs", "expected_reason"),
    [
        ({}, "MISSING_REQUIRED"),
        ({"message": 1}, "INVALID_VALUE"),
        ({"message": "hi", "mode": "C"}, "INVALID_VALUE"),
        ({"message": "hi", "extra": True}, "UNKNOWN_ARGUMENT"),
    ],
)
async def test_parameter_errors_do_not_create_an_operation(
    async_tool_database, inputs: dict[str, object], expected_reason: str
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, skill = await _seeded(factory, {"invocation_contract": CONTRACT})

    with pytest.raises(ToolError) as error:
        await reserve_operation(
            factory,
            context,
            skill=skill,
            input_data=inputs,
            call_id="call-1",
            completion_mode=CompletionMode.DETACH,
        )

    assert error.value.code == "SKILL_INVOCATION_INVALID"
    assert error.value.detail["reason"] == expected_reason
    assert error.value.retryable is True
    assert await _operation_count(factory) == 0


async def test_missing_contract_does_not_create_an_operation(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, skill = await _seeded(factory, {})

    with pytest.raises(ToolError) as error:
        await reserve_operation(
            factory,
            context,
            skill=skill,
            input_data={},
            call_id="call-1",
            completion_mode=CompletionMode.DETACH,
        )

    assert error.value.code == "SKILL_INVOCATION_INVALID"
    assert error.value.detail["reason"] == "CONTRACT_MISSING"
    assert error.value.outcome().evidence.diagnostic == {
        "detail": {"reason": "CONTRACT_MISSING", "repair": "REIMPORT_SKILL"},
        "action_owner": "ADMIN",
    }
    assert error.value.retryable is False
    assert await _operation_count(factory) == 0


async def test_channel_mismatch_does_not_create_an_operation(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, skill = await _seeded(factory, {"invocation_contract": CONTRACT})

    with pytest.raises(ToolError) as error:
        await reserve_operation(
            factory,
            context,
            skill=skill,
            input_data={"message": "hi"},
            call_id="call-1",
            completion_mode=CompletionMode.DETACH,
            argv=("--message", "hi"),
        )

    assert error.value.detail["reason"] == "CHANNEL_MISMATCH"
    assert await _operation_count(factory) == 0


async def test_valid_parameters_create_one_operation(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, skill = await _seeded(factory, {"invocation_contract": CONTRACT})

    operation = await reserve_operation(
        factory,
        context,
        skill=skill,
        input_data={"message": "hi", "count": 2, "mode": "A"},
        call_id="call-1",
        completion_mode=CompletionMode.DETACH,
    )

    assert operation.input_hash.startswith("sha256:")
    assert operation.status.value == "SUBMIT_PENDING"
    async with factory() as session:
        outbox = await session.scalar(
            select(ToolControlOutbox).where(ToolControlOutbox.operation_id == operation.id)
        )
    assert outbox is not None
