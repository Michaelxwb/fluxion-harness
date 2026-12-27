"""TASK-018 (FEAT-15): long-running Sync Skill persistent local waits.

Real boundaries: real PG / isolated datastore, real subprocess execution (dev-unsafe), real
default Runtime executor assembly and real canonical event/continuation code. Only the model
HTTP endpoint is a deterministic transport and the subprocess is a fixture Skill.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import time
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_core.adjudication.policy import AdjudicationPolicy
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.skill import OutputFile
from muad_agent_core.tools.pipeline import PreparedToolCall, ReviewRequired, ToolPolicyDecision
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionIdentity,
    ExecutionLeaseLost,
    claim_continuation,
    has_ready,
    try_wait,
)
from muad_agent_runtime.application.async_tools.local_skill_wait import (
    LocalSkillOwner,
    LocalSkillProbe,
    claim_local_skill_operation,
    commit_local_skill_result,
    probe_local_skills_batch,
    recover_expired_local_skills,
    renew_local_skills_batch,
)
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.attachments.output_service import (
    _TRUST_REGISTRY,
    OutputArtifactError,
    OutputArtifactWriter,
    OutputScope,
    RegistrationGuard,
    SkillOutputArtifactRegistrar,
    register_verified_skill_outputs,
)
from muad_agent_runtime.application.attachments.tool_results import ArtifactResultWriter
from muad_agent_runtime.application.continuation_execution import continuation_executor
from muad_agent_runtime.application.executor import default_executor_factory
from muad_agent_runtime.application.local_skill_supervisor import (
    LocalSkillEntry,
    LocalSkillSupervisor,
    LocalSkillSuspension,
    close_local_skill_supervisor,
    local_skill_supervisor,
)
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation, ToolOperation
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    RunInterrupt,
    RunRecord,
    RuntimeSnapshot,
    ToolCallAudit,
)
from muad_api import render_metrics
from muad_common import process_settings, reset_settings_cache
from muad_contracts import (
    CompletionMode,
    OperationKind,
    OperationStatus,
    ResolvedSkill,
    RunRequest,
    RunStatus,
    ToolCompletedEvent,
    ToolEventOutcome,
)
from muad_contracts.enums import SkillExecutionMode
from muad_contracts.platform_settings import NullPlatformSettingsClient
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.conftest import FakeResolveClient, TenantContext
from agent_runtime.model_control_support import (
    MemberSeed,
    ready_control,
    seed_member,
    seed_model,
)
from tests.async_tool_slots import occupy_slot
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration

ENTRY_ID = uuid.uuid4()
SKILL_KEY = "local-wait-skill"
STORAGE_KEY = "skills/local-wait/1.0.0/skill.zip"
CONTRACT = {
    "version": 1,
    "invocation": "stdin",
    "schema": {
        "type": "object",
        "properties": {
            "seconds": {"type": "number"},
            "pad": {"type": "integer"},
            "write_output": {"type": "boolean"},
            "spawn_child": {"type": "boolean"},
            "pid_dir": {"type": "string"},
        },
        "additionalProperties": False,
    },
}
SCRIPT = (
    "import json, os, subprocess, sys, time\n"
    "from pathlib import Path\n"
    "payload = json.load(sys.stdin)\n"
    "if payload.get('spawn_child'):\n"
    "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "    Path(payload['pid_dir'], 'child.pid').write_text(str(child.pid))\n"
    "if payload.get('pid_dir'):\n"
    "    Path(payload['pid_dir'], 'main.pid').write_text(str(os.getpid()))\n"
    "time.sleep(float(payload.get('seconds', 0)))\n"
    "if payload.get('write_output'):\n"
    "    out = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
    "    (out / 'report.txt').write_text('report-body')\n"
    "pad = 'x' * payload.get('pad', 0)\n"
    "print(json.dumps({'slept': payload.get('seconds', 0), 'ok': True, 'body': pad + 'MIDDLE_OK' + pad}))\n"
)


class _Credentials:
    def __init__(self, member: MemberSeed) -> None:
        self._member = member

    async def resolve_credentials(
        self, *, tenant_id: str, payload: dict[str, Any], trace_id: str = ""
    ) -> dict[str, Any]:
        member = self._member
        if payload.get("deployment_id") is None:
            return {
                "model": {"id": str(payload["model_id"]), "api_key": member.api_key},
                "mcp_servers": [],
            }
        return {
            "model": {
                "model_id": str(payload["model_id"]),
                "deployment_id": str(payload["deployment_id"]),
                "credential_id": str(payload["credential_id"]),
                "credential_revision": int(payload["expected_revision"]),
                "key_resource_id": str(member.key_resource_id),
                "quota_group_id": None,
                "provider_key": "openai",
                "base_url": "https://api.example.com/v1",
                "api_key": member.api_key,
            },
            "mcp_servers": [],
        }


def _payload(tenant: TenantContext, entry_id: uuid.UUID) -> dict[str, Any]:
    return {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {"type": "WECOM", "entry_id": str(entry_id), "bot_id": "bot-local-wait"},
        "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": "run local wait skill"},
    }


def _install_skill(fake_resolve: FakeResolveClient, artifact_root: Path) -> ResolvedSkill:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "SKILL.md",
            (
                "---\nname: local-wait-skill\ndescription: local wait fixture\n"
                "execution: sync\n---\n\n# Local wait\n"
            ),
        )
        package.writestr("scripts/main.py", SCRIPT)
    data = archive.getvalue()
    checksum = "sha256:" + hashlib.sha256(data).hexdigest()
    stored = artifact_root / STORAGE_KEY
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(data)
    skill = ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key=SKILL_KEY,
        name="Local wait skill",
        description="local wait fixture",
        risk_level="normal",
        version="1.0.0",
        checksum=checksum,
        storage_key=STORAGE_KEY,
        execution_mode=SkillExecutionMode.SYNC,
        frontmatter={"invocation_contract": CONTRACT},
        source="ADMIN",
    )
    fake_resolve.response = fake_resolve.response.model_copy(update={"skills": [skill]})
    return skill


def _model_transport(
    requests: list[dict[str, Any]],
    *,
    tool_input: dict[str, Any] | None = None,
    extra_arguments: dict[str, Any] | None = None,
):
    arguments = {
        "target": "skill",
        "skill_key": SKILL_KEY,
        "input": tool_input or {"seconds": 0},
        **(extra_arguments or {}),
    }
    call_id = f"call_local_{uuid.uuid4().hex[:8]}"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        tool_messages = [m for m in body.get("messages", []) if m.get("role") == "tool"]
        if not tool_messages:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "execute",
                            "arguments": json.dumps(arguments),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            content = str(tool_messages[-1].get("content") or "")
            message = {"role": "assistant", "content": f"FINAL:{content[:400]}"}
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    return httpx.MockTransport(handler), call_id


@pytest.fixture
async def local_env(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[dict[str, Any]]:
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("SANDBOX_MODE", "dev-unsafe")
    monkeypatch.setenv("ARTIFACT_ROOT", str(artifact_root))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("SKILL_CACHE_ROOT", str(tmp_path / "skill-cache"))
    monkeypatch.setenv("CONSOLE_PLATFORM_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LOCAL_SKILL_INLINE_GRACE_MS", "5000")
    monkeypatch.setenv("LOCAL_SKILL_PRESSURE_GRACE_MS", "500")
    reset_settings_cache()
    model_id = await seed_model(tenant.tenant_id)
    member = await seed_member(tenant.tenant_id, model_id)
    await ready_control(tenant.tenant_id)
    model = fake_resolve.response.model.model_copy(
        update={
            "id": model_id,
            "revision": 1,
            "base_url": "https://api.example.com/v1",
            "params": {"temperature": 0.0, "max_tokens": 64},
        }
    )
    fake_resolve.response = fake_resolve.response.model_copy(update={"model": model})
    requests: list[dict[str, Any]] = []
    supervisor = ExecutionSupervisor()
    env: dict[str, Any] = {
        "tenant": tenant,
        "fake_resolve": fake_resolve,
        "artifact_root": artifact_root,
        "tmp_path": tmp_path,
        "requests": requests,
        "credentials": _Credentials(member),
        "supervisor": supervisor,
        "monkeypatch": monkeypatch,
    }
    if fake_resolve.response.skills:
        _install_skill(fake_resolve, artifact_root)

    def configure_transport(
        *, tool_input: dict[str, Any] | None = None, extra_arguments: dict[str, Any] | None = None
    ) -> str:
        transport, call_id = _model_transport(
            requests, tool_input=tool_input, extra_arguments=extra_arguments
        )
        env["transport"] = transport

        def factory() -> Any:
            return partial(
                default_executor_factory,
                model_transport=transport,
                artifact_writer=ArtifactResultWriter(artifact_root, get_session_factory),
            )

        env["factory"] = factory()
        return call_id

    env["configure"] = configure_transport
    configure_transport()
    try:
        yield env
    finally:
        await close_local_skill_supervisor()
        await supervisor.close()


async def _run_row(run_id: uuid.UUID) -> RunRecord:
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None
        return row


async def _operation_rows(tenant_id: str) -> list[ToolOperation]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(ToolOperation).where(ToolOperation.tenant_id == tenant_id)
            )
        )


async def _event_types(tenant_id: str) -> list[str]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(CanonicalEvent.event_type)
                .where(CanonicalEvent.tenant_id == tenant_id)
                .order_by(CanonicalEvent.seq)
            )
        )


async def _artifact_rows(tenant_id: str, run_id: uuid.UUID) -> list[Artifact]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(Artifact).where(
                    Artifact.tenant_id == tenant_id, Artifact.run_id == run_id
                )
            )
        )


def _metric_value(name: str, labels: dict[str, str]) -> float:
    wanted = ",".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
    for line in render_metrics().splitlines():
        if not line.startswith(name):
            continue
        head, _, value = line.rpartition(" ")
        if not head.endswith("{" + wanted + "}"):
            continue
        try:
            return float(value)
        except ValueError:
            continue
    return 0.0


async def _wait_until(predicate, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not reached in time")


async def _start_run(
    env: dict[str, Any], *, reply: str | None = None, entry_id: uuid.UUID = ENTRY_ID,
) -> uuid.UUID:
    tenant = env["tenant"]
    payload = _payload(tenant, entry_id)
    if reply:
        payload["message"]["text"] = reply
    request = RunRequest.model_validate(payload)
    async with get_session_factory()() as session:
        service = RunService(
            session,
            env["fake_resolve"],
            "test-instance",
            NullPlatformSettingsClient(),
            executor_factory=env["factory"],
            credentials_client=env["credentials"],
            supervisor=env["supervisor"],
            artifact_root=str(env["artifact_root"]),
        )
        started = await service.start(request, tenant.tenant_id)
        events = started.events
        if hasattr(events, "aclose"):
            await events.aclose()
        return started.run_id


async def _cancel_run(env: dict[str, Any], run_id: uuid.UUID) -> None:
    tenant = env["tenant"]
    async with get_session_factory()() as session:
        service = RunService(
            session,
            env["fake_resolve"],
            "test-instance",
            NullPlatformSettingsClient(),
            executor_factory=env["factory"],
            credentials_client=env["credentials"],
            supervisor=env["supervisor"],
            artifact_root=str(env["artifact_root"]),
        )
        await service.cancel_run(run_id, tenant.tenant_id)


async def _resume_run(
    env: dict[str, Any], run_id: uuid.UUID, *, instance: str = "resume-test"
) -> None:
    claimed = await claim_continuation(
        get_session_factory(), instance_id=instance, lease_sec=60, run_id=run_id
    )
    assert claimed is not None and claimed.id == run_id
    supervisor = ExecutionSupervisor()
    try:
        execute = continuation_executor(
            FakeResolveClient(response=env["fake_resolve"].response),
            env["credentials"],  # type: ignore[arg-type]
            NullPlatformSettingsClient(),
            supervisor,
            env["factory"],
            instance_id=instance,
        )
        await execute(claimed)
    finally:
        await supervisor.close()


def _script_tool_rounds(env: dict[str, Any], rounds: list[list[str]]) -> None:
    env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    env["monkeypatch"].setenv("MUAD_ADJUDICATION_BACKEND", "builtin")
    reset_settings_cache()

    def tool_call(key: str) -> dict[str, object]:
        if key == "ask_user":
            return {
                "id": key, "type": "function",
                "function": {"name": key, "arguments": json.dumps({"question": "确认继续吗？"})},
            }
        arguments = {
            "target": "skill",
            "skill_key": SKILL_KEY,
            "input": {"seconds": 0.6, "pad": 6000 if key in {"large", "review"} else 0},
        }
        return {
            "id": key,
            "type": "function",
            "function": {"name": "execute", "arguments": json.dumps(arguments)},
        }

    def handler(request: httpx.Request) -> httpx.Response:
        index = len(env["requests"])
        env["requests"].append(json.loads(request.content))
        calls = [tool_call(key) for key in rounds[index]] if index < len(rounds) else []
        message: dict[str, object] = {"role": "assistant", "content": "" if calls else "ok"}
        if calls:
            message["tool_calls"] = calls
        return httpx.Response(200, json={
            "choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        })

    env["factory"] = partial(
        default_executor_factory,
        model_transport=httpx.MockTransport(handler),
        artifact_writer=ArtifactResultWriter(env["artifact_root"], get_session_factory),
    )


async def _resume_after_skills(env: dict[str, Any], run_id: uuid.UUID, count: int) -> None:
    async def ready() -> bool:
        run = await _run_row(run_id)
        assert run.status != RunStatus.FAILED
        rows = await _operation_rows(run.tenant_id)
        return len(rows) == count and all(row.status == OperationStatus.COMPLETED for row in rows)

    await _wait_until(ready)
    await _resume_run(env, run_id)


async def test_second_local_wait_restores_first_external_result(local_env: dict[str, Any]) -> None:
    _script_tool_rounds(local_env, [["large"], ["small"]])
    run_id = await _start_run(local_env)
    await _resume_after_skills(local_env, run_id, 1)
    await _resume_after_skills(local_env, run_id, 2)
    bodies = [
        message["content"]
        for request in local_env["requests"]
        for message in request["messages"]
        if message.get("tool_call_id") == "large"
    ]
    assert len(bodies) == 2 and "artifact_id" in bodies[0]
    assert bodies[0] == bodies[1]
    assert (await _run_row(run_id)).status == RunStatus.COMPLETED


@pytest.mark.parametrize("review_first", [False, True])
async def test_review_waits_for_local_skill_before_model(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, review_first: bool,
) -> None:
    from unittest.mock import AsyncMock

    from muad_agent_runtime.application import human_question

    adjudicate = AdjudicationPolicy.__call__

    async def policy(self: AdjudicationPolicy, call: PreparedToolCall) -> ToolPolicyDecision:
        if call.call_id in self.approved_reviews or call.call_id in self.rejected_reviews:
            return await adjudicate(self, call)
        if call.call_id == "review":
            raise ReviewRequired(call.call_id, "review command", "confirm")
        return ToolPolicyDecision(True)

    monkeypatch.setattr(AdjudicationPolicy, "__call__", policy)
    monkeypatch.setattr(human_question, "_notify_waiting_confirmation", AsyncMock())
    calls = ["review", "large"] if review_first else ["large", "review"]
    _script_tool_rounds(local_env, [calls])
    run_id = await _start_run(local_env)
    await _resume_after_skills(local_env, run_id, 1)
    assert (await _run_row(run_id)).status == RunStatus.WAITING_INPUT
    assert len(local_env["requests"]) == 1
    async with get_session_factory()() as session:
        interrupt = await session.scalar(sa.select(RunInterrupt).where(RunInterrupt.run_id == run_id))
        assert interrupt is not None and interrupt.interrupt_type == "COMMAND_REVIEW"
        assert interrupt.proposal_json["tool_call_id"] == "review"
        facts = await session.scalars(sa.select(CanonicalEvent.payload_json).where(
            CanonicalEvent.run_id == run_id, CanonicalEvent.event_type == "TOOL_CALL",
        ))
        assert sorted(item["tool_call_id"] for item in facts) == sorted(calls)

    assert await _start_run(local_env, reply="批准" if review_first else "拒绝") == run_id
    if review_first:
        await _resume_after_skills(local_env, run_id, 2)
    await _wait_until(lambda: _status_is(run_id, RunStatus.COMPLETED))
    assert len(local_env["requests"]) == 2
    messages = [m for m in local_env["requests"][-1]["messages"] if m["role"] == "tool"]
    assert [message["tool_call_id"] for message in messages] == calls
    reviewed = next(message["content"] for message in messages if message["tool_call_id"] == "review")
    assert ("artifact_id" in reviewed) == review_first
    assert "artifact_id" in next(m["content"] for m in messages if m["tool_call_id"] == "large")
    assert "待人工审批" not in reviewed
    assert len(await _operation_rows(local_env["tenant"].tenant_id)) == (2 if review_first else 1)


async def _occupy_other_slots(supervisor: ExecutionSupervisor) -> None:
    for _ in range(supervisor.slot_limit - 1):
        assert await occupy_slot(supervisor, uuid.uuid4(), asyncio.Event().wait)


def _hold_pressure_check(supervisor: ExecutionSupervisor, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    # 子进程写 PID 时可能已过压力窗口，显式控制取消提交与让位判断的顺序。
    cancelled = asyncio.Event()
    check = supervisor.wait_for_pressure

    async def after_cancel(
        run_id: uuid.UUID, task: asyncio.Task[object], *, deadline: float, can_yield: Callable[[], bool],
    ) -> None:
        await cancelled.wait()
        await check(run_id, task, deadline=deadline, can_yield=can_yield)

    monkeypatch.setattr(supervisor, "wait_for_pressure", after_cancel)
    return cancelled


@pytest.mark.parametrize("pressure", ["none", "queued", "cancelled", "cancel_after_handoff", "disabled"])
async def test_full_slots_only_handoff_for_a_queued_run(
    local_env: dict[str, Any], pressure: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = local_env["tenant"]
    supervisor: ExecutionSupervisor = local_env["supervisor"]
    cancelled = _hold_pressure_check(supervisor, monkeypatch) if pressure == "cancelled" else None
    handoff = pressure in ("queued", "cancel_after_handoff")
    if pressure == "disabled":
        monkeypatch.setenv("LOCAL_SKILL_PRESSURE_GRACE_MS", "5000")
        reset_settings_cache()
    await _occupy_other_slots(supervisor)
    pid_dir: Path = local_env["tmp_path"]
    call_id = local_env["configure"](
        tool_input={"seconds": 1.3, "write_output": True, "pid_dir": str(pid_dir)}
    )
    run_id = await _start_run(local_env)
    await _wait_until(lambda: _file_exists(pid_dir / "main.pid"))
    assert supervisor.free_slots == 0
    if pressure != "none":
        queued = await _start_run(local_env, entry_id=uuid.uuid4())
        assert queued != run_id and (await _run_row(queued)).status == RunStatus.CREATED
        if cancelled is not None:
            assert queued in supervisor._queued
            await _cancel_run(local_env, queued)
            assert (await _run_row(queued)).status == RunStatus.CANCELLED
            assert queued not in supervisor._queued
            cancelled.set()
    if handoff:
        await _wait_until(lambda: _status_is(run_id, RunStatus.WAITING_TOOL))
        if pressure == "cancel_after_handoff":
            await _cancel_run(local_env, queued)
            assert (await _run_row(queued)).status == RunStatus.CANCELLED
        waiting = await _run_row(run_id)
        assert waiting.lease_owner is None and waiting.lease_until is None
        await _resume_after_skills(local_env, run_id, 1)
        operation, = await _operation_rows(tenant.tenant_id)
        assert operation.source_tool_call_id == call_id and operation.execution_epoch == 1
    else:
        await _wait_until(lambda: _status_is(run_id, RunStatus.COMPLETED))
        assert await _operation_rows(tenant.tenant_id) == []
    assert (await _run_row(run_id)).status == RunStatus.COMPLETED
    events = await _event_types(tenant.tenant_id)
    assert events.count("RUN_WAITING_TOOL") == events.count("RUN_RESUMED") == int(handoff)
    assert events.count("TOOL_CALL_STARTED") == events.count("TOOL_CALL") == 1
    assert len(await _artifact_rows(tenant.tenant_id, run_id)) == 1


@pytest.mark.parametrize("second", ["ask_user", "another_skill"])
async def test_pressure_preserves_multi_tool_rounds(
    local_env: dict[str, Any], second: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from muad_agent_runtime.application import human_question

    monkeypatch.setattr(human_question, "_notify_waiting_confirmation", AsyncMock())
    _script_tool_rounds(local_env, [["first", second]])
    monkeypatch.setenv("LOCAL_SKILL_INLINE_GRACE_MS", "5000")
    reset_settings_cache()
    supervisor: ExecutionSupervisor = local_env["supervisor"]
    await _occupy_other_slots(supervisor)
    run_id = await _start_run(local_env)
    await _wait_until(lambda: _status_is(run_id, RunStatus.RUNNING))
    queued = await _start_run(local_env, entry_id=uuid.uuid4())
    assert (await _run_row(queued)).status == RunStatus.CREATED
    status = RunStatus.WAITING_INPUT if second == "ask_user" else RunStatus.COMPLETED
    await _wait_until(lambda: _status_is(run_id, status))
    assert await _operation_rows(local_env["tenant"].tenant_id) == []
    assert "RUN_WAITING_TOOL" not in await _event_types(local_env["tenant"].tenant_id)


async def test_zero_grace_keeps_immediate_local_wait(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCAL_SKILL_INLINE_GRACE_MS", "0")
    reset_settings_cache()
    local_env["configure"](tool_input={"seconds": 0.1})
    run_id = await _start_run(local_env)
    await _resume_after_skills(local_env, run_id, 1)
    assert (await _run_row(run_id)).status == RunStatus.COMPLETED
    events = await _event_types(local_env["tenant"].tenant_id)
    assert events.count("RUN_WAITING_TOOL") == events.count("RUN_RESUMED") == 1


async def test_short_sync_skill_stays_inline_without_tool_operation_or_wait_event(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    run_id = await _start_run(local_env)

    async def completed() -> bool:
        return (await _run_row(run_id)).status is RunStatus.COMPLETED

    await _wait_until(completed, timeout=10)
    assert await _operation_rows(tenant.tenant_id) == []
    event_types = await _event_types(tenant.tenant_id)
    assert "RUN_WAITING_TOOL" not in event_types
    assert event_types.count("TOOL_CALL") == 1
    assert len(local_env["requests"]) == 2
    assert local_skill_supervisor().active_count == 0


@pytest.mark.parametrize("pad", [1500, 6000])
async def test_long_sync_skill_waits_releases_lease_and_resumes_same_round(
    local_env: dict[str, Any], pad: int,
) -> None:
    tenant = local_env["tenant"]
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    waiting_before = _metric_value("local_skill_wait_total", {"state": "WAITING", "reason": "ENTERED"})
    exited_before = _metric_value("local_skill_wait_total", {"state": "EXITED", "reason": "COMPLETED"})
    call_id = local_env["configure"](
        tool_input={"seconds": 1.3, "write_output": True, "pad": pad}
    )
    run_id = await _start_run(local_env)

    async def waiting() -> bool:
        return (await _run_row(run_id)).status is RunStatus.WAITING_TOOL

    await _wait_until(waiting, timeout=10)
    run = await _run_row(run_id)
    assert run.lease_owner is None and run.lease_until is None
    operations = await _operation_rows(tenant.tenant_id)
    assert len(operations) == 1
    operation = operations[0]
    assert operation.operation_kind is OperationKind.LOCAL_SKILL
    assert operation.completion_mode is CompletionMode.JOIN
    assert operation.source_tool_call_id == call_id
    assert operation.execution_owner is not None and operation.execution_epoch == 1
    assert "RUN_WAITING_TOOL" in await _event_types(tenant.tenant_id)
    # deferred call must not emit a placeholder TOOL_CALL while waiting
    assert (await _event_types(tenant.tenant_id)).count("TOOL_CALL") == 0
    assert (await _run_row(run_id)).status is RunStatus.WAITING_TOOL

    async def completed() -> bool:
        rows = await _operation_rows(tenant.tenant_id)
        return bool(rows and rows[0].status is OperationStatus.COMPLETED)

    await _wait_until(completed, timeout=15)
    operation = (await _operation_rows(tenant.tenant_id))[0]
    assert operation.result_event_id is not None
    assert (await _run_row(run_id)).task_family == f"skill:{SKILL_KEY}"
    assert local_skill_supervisor().active_count == 0
    assert (
        _metric_value("local_skill_wait_total", {"state": "WAITING", "reason": "ENTERED"})
        == waiting_before + 1
    )
    assert (
        _metric_value("local_skill_wait_total", {"state": "EXITED", "reason": "COMPLETED"})
        == exited_before + 1
    )
    await _assert_committed_skill(tenant.tenant_id, run_id, call_id, operation)
    await _assert_resumed_skill(local_env, run_id, operation, pad)


async def _assert_committed_skill(
    tenant_id: str, run_id: uuid.UUID, call_id: str, operation: ToolOperation,
) -> None:
    event_types = await _event_types(tenant_id)
    assert event_types.count("TOOL_CALL") == 1
    assert "BACKGROUND_RESULT" not in event_types
    async with get_session_factory()() as session:
        event = await session.get(CanonicalEvent, operation.result_event_id)
        assert event is not None
        assert event.event_type == "TOOL_CALL"
        assert event.stream_type == "tool.completed"
        assert event.payload_json["tool_call_id"] == call_id
        assert event.payload_json["outcome"]["business_status"] == "SUCCEEDED"
        assert "slept" in event.payload_json["preview"]
    skill_ref = operation.submission_json["skill"]
    assert isinstance(skill_ref, dict)
    assert set(skill_ref) == {"skill_id", "artifact_id", "version", "checksum"}
    trust = operation.submission_json.get("trust")
    assert isinstance(trust, dict) and trust["registerable"] is True
    assert trust["outputs"][0]["relative_path"] == "report.txt"
    assert trust["outputs"][0]["artifact_id"]
    assert len(await _artifact_rows(tenant_id, run_id)) == 1


async def _assert_resumed_skill(
    local_env: dict[str, Any], run_id: uuid.UUID, operation: ToolOperation, pad: int,
) -> None:
    with capture_sql(get_engine()) as statements:
        await _resume_run(local_env, run_id)
    run = await _run_row(run_id)
    assert run.status is RunStatus.COMPLETED
    assert run.task_family == f"skill:{SKILL_KEY}"
    assert not any("UPDATE runtime.run_record SET" in sql and "task_family=" in sql for sql in statements)
    assert not any(
        " ".join(sql.split()).startswith(
            "SELECT runtime.canonical_event.event_type, runtime.canonical_event.payload_json "
            "FROM runtime.canonical_event"
        )
        for sql in statements
    )
    requests = local_env["requests"]
    assert len(requests) == 2, "same round must not duplicate model calls"
    tool_messages = [m for m in requests[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert "slept" in tool_messages[0]["content"]
    if pad == 1500:
        assert 4096 < len(tool_messages[0]["content"].encode()) <= 8192
        assert "MIDDLE_OK" in tool_messages[0]["content"]
    else:
        artifacts = await _artifact_rows(local_env["tenant"].tenant_id, run_id)
        refs = [row for row in artifacts if row.artifact_type == "TOOL_RESULT"]
        assert len(refs) == 1
        assert refs[0].metadata_json["source_event_id"] == str(operation.result_event_id)
        assert str(refs[0].id) in tool_messages[0]["content"]


async def test_cancelled_waiting_skill_kills_process_group_and_never_commits_result(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    pid_dir = local_env["tmp_path"] / "pids"
    pid_dir.mkdir()
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    cancelled_before = _metric_value(
        "skill_execution_total", {"source": "ADMIN", "status": "CANCELLED"}
    )
    duration_before = _metric_value(
        "skill_execution_duration_seconds_count", {"source": "ADMIN"}
    )
    local_env["configure"](
        tool_input={"seconds": 30, "spawn_child": True, "pid_dir": str(pid_dir)}
    )
    run_id = await _start_run(local_env)

    await _wait_until(partial(_status_is, run_id, RunStatus.WAITING_TOOL))
    await _wait_until(lambda: _file_exists(pid_dir / "main.pid"), timeout=5)
    await _wait_until(lambda: _file_exists(pid_dir / "child.pid"), timeout=5)
    main_pid = int((pid_dir / "main.pid").read_text())
    child_pid = int((pid_dir / "child.pid").read_text())
    # 退出活跃列表后才写取消审计，等本次驱动任务收尾再读库。
    [entry] = local_skill_supervisor().active_entries()
    assert entry.owner.run_id == run_id and entry.drive is not None
    await _cancel_run(local_env, run_id)
    await asyncio.wait_for(asyncio.shield(entry.drive), timeout=10)
    assert await _supervisor_idle()
    assert (await _run_row(run_id)).status is RunStatus.CANCELLED
    operations = await _operation_rows(tenant.tenant_id)
    assert len(operations) == 1 and operations[0].status is OperationStatus.CANCELLED
    assert operations[0].result_event_id is None
    assert "TOOL_CALL" not in await _event_types(tenant.tenant_id)
    assert await _artifact_rows(tenant.tenant_id, run_id) == []
    async with get_session_factory()() as session:
        audit = (await session.scalars(sa.select(ToolCallAudit).where(
            ToolCallAudit.tenant_id == tenant.tenant_id, ToolCallAudit.run_id == run_id,
        ))).one()
        assert audit.status == "ERROR" and audit.error_code == "SKILL_EXECUTION_FAILED"
    assert _metric_value(
        "skill_execution_total", {"source": "ADMIN", "status": "CANCELLED"}
    ) == cancelled_before + 1
    assert _metric_value(
        "skill_execution_duration_seconds_count", {"source": "ADMIN"}
    ) == duration_before + 1
    await _wait_until(partial(_processes_dead, main_pid, child_pid), timeout=8)


async def _file_exists(path: Path) -> bool:
    return path.is_file()


async def _supervisor_idle() -> bool:
    return local_skill_supervisor().active_count == 0


async def _processes_dead(*pids: int) -> bool:
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        return False
    return True


async def test_crash_expired_wait_becomes_unknown_failure_once_and_resumes(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    requests = local_env["requests"]
    pid_dir = local_env["tmp_path"] / "crash-pids"
    pid_dir.mkdir()
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    call_id = local_env["configure"](
        tool_input={"seconds": 30, "spawn_child": True, "pid_dir": str(pid_dir)}
    )
    run_id = await _start_run(local_env)

    async def waiting() -> bool:
        return (await _run_row(run_id)).status is RunStatus.WAITING_TOOL

    await _wait_until(waiting, timeout=10)
    await _wait_until(lambda: _file_exists(pid_dir / "main.pid"), timeout=5)
    await _wait_until(lambda: _file_exists(pid_dir / "child.pid"), timeout=5)
    main_pid = int((pid_dir / "main.pid").read_text())
    child_pid = int((pid_dir / "child.pid").read_text())
    await close_local_skill_supervisor()
    await _wait_until(partial(_processes_dead, main_pid, child_pid), timeout=8)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.tenant_id == tenant.tenant_id)
            .values(execution_lease_until=sa.func.now() - sa.text("interval '1 second'"))
        )
    assert await recover_expired_local_skills(get_session_factory()) == 1
    assert await recover_expired_local_skills(get_session_factory()) == 0
    operations = await _operation_rows(tenant.tenant_id)
    assert len(operations) == 1
    operation = operations[0]
    assert operation.status is OperationStatus.COMPLETED
    assert operation.result_event_id is not None
    async with get_session_factory()() as session:
        event = await session.get(CanonicalEvent, operation.result_event_id)
        assert event is not None
        assert event.payload_json["tool_call_id"] == call_id
        assert event.payload_json["outcome"]["error_code"] == "SKILL_EXECUTION_FAILED"
        assert event.payload_json["outcome"]["outcome_known"] is False
    assert (await _event_types(tenant.tenant_id)).count("TOOL_CALL") == 1
    await _resume_run(local_env, run_id)
    assert (await _run_row(run_id)).status is RunStatus.COMPLETED
    assert len(requests) == 2
    tool_messages = [m for m in requests[1]["messages"] if m.get("role") == "tool"]
    assert "SKILL_EXECUTION_FAILED" in tool_messages[0]["content"]


async def _operation_completed(tenant_id: str) -> bool:
    rows = await _operation_rows(tenant_id)
    return bool(rows and rows[0].status is OperationStatus.COMPLETED)


async def test_per_call_timeout_commits_timed_out_result_without_restarting_process(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    local_env["configure"](
        tool_input={"seconds": 10}, extra_arguments={"timeout_sec": 2.0}
    )
    run_id = await _start_run(local_env)

    async def waiting() -> bool:
        return (await _run_row(run_id)).status is RunStatus.WAITING_TOOL

    await _wait_until(waiting, timeout=10)
    await _wait_until(partial(_operation_completed, tenant.tenant_id), timeout=10)
    operations = await _operation_rows(tenant.tenant_id)
    async with get_session_factory()() as session:
        event = await session.get(CanonicalEvent, operations[0].result_event_id)
        assert event is not None
        assert event.payload_json["outcome"]["business_status"] == "TIMED_OUT", event.payload_json["content"]
    await _resume_run(local_env, run_id)
    assert (await _run_row(run_id)).status is RunStatus.COMPLETED


async def test_register_verified_skill_outputs_revalidates_persisted_trust_facts(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    tmp_path = local_env["tmp_path"]
    artifact_root = local_env["artifact_root"]
    async with get_session_factory()() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=RunStatus.COMPLETED,
            input_text="trust",
            trace_id=uuid.uuid4().hex,
        )
        session.add(run)
        await session.flush()
        run_id, conversation_id = run.id, conversation.id
    workspace_root = tmp_path / "workspace-trust"
    out_dir = workspace_root / "outputs" / "exec-1"
    out_dir.mkdir(parents=True)
    data = b"verified-report"
    checksum = "sha256:" + hashlib.sha256(data).hexdigest()
    (out_dir / "report.txt").write_bytes(data)
    trust_facts = {
        "execution_id": "exec-1",
        "workspace_relative_dir": "outputs/exec-1",
        "registerable": True,
        "reason": "OK",
        "outputs": [
            {
                "relative_path": "report.txt",
                "workspace_relative_path": "outputs/exec-1/report.txt",
                "size": len(data),
                "checksum": checksum,
                "artifact_id": None,
                "error": None,
            }
        ],
    }
    _TRUST_REGISTRY.pop((tenant.tenant_id, run_id), None)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(
            tenant.tenant_id,
            run_id,
            conversation_id,
            agent_id=tenant.agent_id,
            user_id=tenant.platform_user_id,
        ),
    )
    with pytest.raises(OutputArtifactError, match="trust facts"):
        await register_verified_skill_outputs(
            writer, trust_facts={**trust_facts, "execution_id": "exec-2"}, workspace_root=workspace_root,
        )
    entries = await register_verified_skill_outputs(
        writer, trust_facts=trust_facts, workspace_root=workspace_root
    )
    assert entries and entries[0]["artifact_id"]
    artifact_id = entries[0]["artifact_id"]
    _TRUST_REGISTRY.pop((tenant.tenant_id, run_id), None)
    again = await register_verified_skill_outputs(
        OutputArtifactWriter(
            artifact_root=artifact_root,
            session_factory=get_session_factory,
            scope=OutputScope(
                tenant.tenant_id,
                run_id,
                conversation_id,
                agent_id=tenant.agent_id,
                user_id=tenant.platform_user_id,
            ),
        ),
        trust_facts=trust_facts,
        workspace_root=workspace_root,
    )
    assert again[0]["artifact_id"] == artifact_id
    (out_dir / "report.txt").write_bytes(b"tampered-report")
    _TRUST_REGISTRY.pop((tenant.tenant_id, run_id), None)
    tampered = await register_verified_skill_outputs(
        OutputArtifactWriter(
            artifact_root=artifact_root,
            session_factory=get_session_factory,
            scope=OutputScope(
                tenant.tenant_id,
                run_id,
                conversation_id,
                agent_id=tenant.agent_id,
                user_id=tenant.platform_user_id,
            ),
        ),
        trust_facts=trust_facts,
        workspace_root=workspace_root,
    )
    assert tampered[0]["error"] == "SKILL_OUTPUT_CHANGED"


async def _seed_run(
    tenant: TenantContext, *, suffix: str, with_continuation: bool = False
) -> RunRecord:
    async with get_session_factory()() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        snapshot = RuntimeSnapshot(
            tenant_id=tenant.tenant_id,
            agent_revision=1,
            model_revision=1,
            agent_json={},
            model_json={},
            skill_catalog_json=[],
            mcp_catalog_json=[],
            prompt_template_version="v1",
            content_hash=f"sha256:{uuid.uuid4().hex}",
        )
        session.add(snapshot)
        await session.flush()
        now = datetime.now(UTC)
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            snapshot_id=snapshot.id,
            status=RunStatus.RUNNING,
            input_text=f"probe-{suffix}",
            trace_id=uuid.uuid4().hex,
            lease_owner="owner-a",
            execution_epoch=1,
            lease_until=now + timedelta(minutes=2),
            deadline_at=now + timedelta(minutes=5),
        )
        session.add(run)
        await session.flush()
        if with_continuation:
            session.add(
                RunContinuation(
                    tenant_id=tenant.tenant_id,
                    run_id=run.id,
                    snapshot_id=snapshot.id,
                    runner_state_json={},
                    context_upto_seq=0,
                    consumed_event_seq=0,
                    turns=0,
                    tool_calls=0,
                    wait_generation=1,
                )
            )
            await session.flush()
        return run


async def _claim_pair(tenant: TenantContext) -> list[LocalSkillOwner]:
    runs = [await _seed_run(tenant, suffix=str(index)) for index in range(2)]
    owners: list[LocalSkillOwner] = []
    for index, run in enumerate(runs):
        op = await claim_local_skill_operation(
            get_session_factory(),
            ExecutionIdentity(run.tenant_id, run.id, "owner-a", 1),
            actor_user_id=run.user_id,
            source_tool_call_id=f"call-{index}",
            input_hash="sha256:" + "a" * 64,
            submission_json={"tool_call_id": f"call-{index}"},
            lease_sec=60,
        )
        owners.append(LocalSkillOwner(op.tenant_id, op.id, "owner-a", 1))
    return owners


async def test_local_skill_probe_and_renew_batches_are_single_statement_and_fenced(
    tenant: TenantContext,
) -> None:
    owners = await _claim_pair(tenant)
    with capture_sql(get_engine()) as statements:
        probes = await probe_local_skills_batch(get_session_factory(), owners)
    assert len(statements) == 1 and "unnest(" in statements[0]
    assert len(probes) == 2 and all(not p.cancel for p in probes.values())
    invalid = [
        replace(owners[0], tenant_id="other-tenant"),
        replace(owners[1], epoch=2),
        replace(owners[0], operation_id=uuid.uuid4()),
    ]
    rejected = await probe_local_skills_batch(get_session_factory(), invalid)
    assert set(rejected) == {owner.operation_id for owner in invalid}
    assert all(probe.cancel and probe.reason == "CANCELLED" for probe in rejected.values())
    with capture_sql(get_engine()) as statements:
        renewed = await renew_local_skills_batch(
            get_session_factory(), [(owner, 60.0) for owner in owners]
        )
    assert len(statements) == 1
    assert all(renewed.values())
    async with get_session_factory().begin() as locker:
        await locker.scalar(sa.select(ToolOperation).where(
            ToolOperation.id == owners[0].operation_id,
        ).with_for_update())
        async with asyncio.timeout(2):
            mixed = await renew_local_skills_batch(
                get_session_factory(), [(owner, 60.0) for owner in owners],
            )
        assert mixed[(tenant.tenant_id, owners[0].operation_id, "owner-a", 1)] is None
        assert mixed[(tenant.tenant_id, owners[1].operation_id, "owner-a", 1)] is True
    stale = await renew_local_skills_batch(
        get_session_factory(),
        [
            (LocalSkillOwner(owner.tenant_id, owner.operation_id, "other-owner", 1), 60.0)
            for owner in owners
        ],
    )
    assert not any(stale.values())


async def test_local_skill_probe_distinguishes_cancellation_completion_and_expiry(
    tenant: TenantContext,
) -> None:
    owners = await _claim_pair(tenant)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == owners[0].operation_id)
            .values(cancel_requested=True, status=OperationStatus.CANCELLED)
        )
    probes = await probe_local_skills_batch(get_session_factory(), owners)
    assert probes[owners[0].operation_id].cancel is True
    assert probes[owners[0].operation_id].reason == "CANCELLED"
    assert probes[owners[1].operation_id].cancel is False
    # a completed operation with a committed result is not cancelled by a probe
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == owners[1].operation_id)
            .values(status=OperationStatus.COMPLETED, result_event_id=uuid.uuid4())
        )
    probes = await probe_local_skills_batch(get_session_factory(), owners[1:])
    assert probes[owners[1].operation_id].cancel is False
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == owners[1].operation_id)
            .values(status=OperationStatus.RUNNING, result_event_id=None)
        )
    # expired lease is a lease-lost reason (not silent cancellation)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == owners[1].operation_id)
            .values(execution_lease_until=sa.func.now() - sa.text("interval '1 second'"))
        )
    probes = await probe_local_skills_batch(get_session_factory(), owners[1:])
    assert probes[owners[1].operation_id].cancel is True
    assert probes[owners[1].operation_id].reason == "LEASE_LOST"


async def test_recover_expired_local_skill_with_result_event_restores_single_result(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    run = await _seed_run(tenant, suffix="recovered", with_continuation=True)
    op = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-recovered",
        input_hash="sha256:" + "b" * 64,
        submission_json={"tool_call_id": "call-recovered", "tool_name": "execute"},
        lease_sec=60,
    )
    owner = LocalSkillOwner(op.tenant_id, op.id, "owner-a", 1)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
    event_id = await commit_local_skill_result(
        get_session_factory(),
        owner,
        ToolCompletedEvent(
            tool_call_id="call-recovered",
            tool_name="execute",
            status="OK",
            outcome=ToolEventOutcome(business_status="SUCCEEDED", failure_layer="NONE"),
            content='{"ok": true}',
        ),
    )
    # simulate crash after result commit but before completion materialization
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == op.id)
            .values(
                status=OperationStatus.RUNNING,
                result_event_id=event_id,
                execution_lease_until=sa.func.now() - sa.text("interval '1 second'"),
            )
        )
    assert await recover_expired_local_skills(get_session_factory()) == 1
    assert await recover_expired_local_skills(get_session_factory()) == 0
    claimed = await claim_continuation(
        get_session_factory(), instance_id="recover-claim", lease_sec=60, run_id=run.id
    )
    assert claimed is not None and claimed.id == run.id
    assert (await _event_types(tenant.tenant_id)).count("TOOL_CALL") == 1


async def test_multiple_local_skills_in_one_round_commit_both_results_and_audits(
    local_env: dict[str, Any],
) -> None:
    async def allow(self: AdjudicationPolicy, call: PreparedToolCall) -> ToolPolicyDecision:
        return ToolPolicyDecision(True, audit={
            "adjudication_decision": "allow",
            "adjudicator_ref": f"test:{call.call_id}",
            "risk_level": "normal",
            "diagnostic_json": {"adjudication": {"mode": "enforce"}},
        })

    local_env["monkeypatch"].setenv("MUAD_ADJUDICATION_BACKEND", "builtin")
    local_env["monkeypatch"].setattr(AdjudicationPolicy, "__call__", allow)
    tenant = local_env["tenant"]
    requests = local_env["requests"]
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    prefix = f"call_{uuid.uuid4().hex[:6]}"

    def named_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        tool_messages = [m for m in body.get("messages", []) if m.get("role") == "tool"]
        if not tool_messages:
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"{prefix}-1",
                        "type": "function",
                        "function": {
                            "name": "execute",
                            "arguments": json.dumps({
                                "target": "skill", "skill_key": SKILL_KEY,
                                "input": {"seconds": 0.9, "write_output": True},
                            }),
                        },
                    },
                    {
                        "id": f"{prefix}-2",
                        "type": "function",
                        "function": {
                            "name": "execute",
                            "arguments": json.dumps({
                                "target": "skill", "skill_key": SKILL_KEY,
                                "input": {"seconds": 1.0},
                            }),
                        },
                    },
                ],
            }
            finish = "tool_calls"
        else:
            message = {
                "role": "assistant",
                "content": "FINAL:" + "|".join(str(m.get("content") or "")[:120] for m in tool_messages),
            }
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )
    from httpx import MockTransport
    transport = MockTransport(named_transport)
    local_env["factory"] = partial(
        default_executor_factory,
        model_transport=transport,
        artifact_writer=ArtifactResultWriter(
            local_env["artifact_root"], get_session_factory
        ),
    )
    run_id = await _start_run(local_env)

    async def two_ops() -> bool:
        rows = await _operation_rows(tenant.tenant_id)
        return len(rows) == 2 and all(r.status is OperationStatus.COMPLETED for r in rows)

    await _wait_until(two_ops, timeout=15)
    operations = await _operation_rows(tenant.tenant_id)
    assert {op.source_tool_call_id for op in operations} == {f"{prefix}-1", f"{prefix}-2"}
    assert all(op.result_event_id is not None for op in operations)
    async with get_session_factory()() as session:
        events = list(
            await session.scalars(
                sa.select(CanonicalEvent).where(
                    CanonicalEvent.tenant_id == tenant.tenant_id,
                    CanonicalEvent.event_type == "TOOL_CALL",
                )
            )
        )
        audits = list(
            await session.scalars(
                sa.select(ToolCallAudit).where(
                    ToolCallAudit.tenant_id == tenant.tenant_id,
                    ToolCallAudit.run_id == run_id,
                )
            )
        )
    assert {str(e.payload_json["tool_call_id"]) for e in events} == {f"{prefix}-1", f"{prefix}-2"}
    assert {a.tool_call_id for a in audits} == {f"{prefix}-1", f"{prefix}-2"}
    assert all(a.status == "OK" for a in audits)
    for audit in audits:
        assert audit.adjudication_decision == "allow"
        assert audit.adjudicator_ref == f"test:{audit.tool_call_id}"
        assert audit.risk_level == "normal"
        assert audit.diagnostic_json["adjudication"]["mode"] == "enforce"
    assert len(await _artifact_rows(tenant.tenant_id, run_id)) == 1, "one output registered"

    await _resume_run(local_env, run_id)
    assert (await _run_row(run_id)).status is RunStatus.COMPLETED
    assert len(requests) == 2, "same round resumes with one model call"
    tool_messages = [m for m in requests[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_messages) == 2
    assert {m["tool_call_id"] for m in tool_messages} == {f"{prefix}-1", f"{prefix}-2"}
    assert all("slept" in m["content"] for m in tool_messages)


async def test_human_question_after_local_handoff_is_rejected_and_local_wait_wins(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    requests = local_env["requests"]
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    prefix = f"call_{uuid.uuid4().hex[:6]}"

    def transport_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        tool_messages = [m for m in body.get("messages", []) if m.get("role") == "tool"]
        if not tool_messages:
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"{prefix}-skill",
                        "type": "function",
                        "function": {
                            "name": "execute",
                            "arguments": json.dumps({
                                "target": "skill", "skill_key": SKILL_KEY,
                                "input": {"seconds": 0.8},
                            }),
                        },
                    },
                    {
                        "id": f"{prefix}-ask",
                        "type": "function",
                        "function": {
                            "name": "ask_user",
                            "arguments": json.dumps({"question": "确认继续吗？"}),
                        },
                    },
                ],
            }
            finish = "tool_calls"
        else:
            message = {
                "role": "assistant",
                "content": "FINAL:" + "|".join(str(m.get("content") or "")[:160] for m in tool_messages),
            }
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    from httpx import MockTransport
    transport = MockTransport(transport_handler)
    local_env["factory"] = partial(
        default_executor_factory,
        model_transport=transport,
        artifact_writer=ArtifactResultWriter(
            local_env["artifact_root"], get_session_factory
        ),
    )
    run_id = await _start_run(local_env)
    await _wait_until(lambda: _status_is(run_id, RunStatus.WAITING_TOOL), timeout=10)
    async with get_session_factory()() as session:
        interrupts = list(
            await session.scalars(
                sa.select(RunInterrupt).where(RunInterrupt.run_id == run_id)
            )
        )
    assert interrupts == []
    await _wait_until(partial(_operation_completed, tenant.tenant_id), timeout=15)
    await _resume_run(local_env, run_id)
    assert (await _run_row(run_id)).status is RunStatus.COMPLETED
    assert len(requests) == 2
    tool_messages = {
        m["tool_call_id"]: m["content"]
        for m in requests[1]["messages"]
        if m.get("role") == "tool"
    }
    assert "COMMON_CONFLICT" in tool_messages[f"{prefix}-ask"]


async def test_human_question_before_local_skill_keeps_human_suspension_and_finishes_inline(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    from muad_agent_runtime.application import human_question

    async def skip_notification(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(human_question, "_notify_waiting_confirmation", skip_notification)
    prefix = f"call_{uuid.uuid4().hex[:6]}"

    def transport_handler(request: httpx.Request) -> httpx.Response:
        requests = local_env["requests"]
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"{prefix}-ask",
                        "type": "function",
                        "function": {
                            "name": "ask_user",
                            "arguments": json.dumps({"question": "确认继续吗？"}),
                        },
                    },
                    {
                        "id": f"{prefix}-skill",
                        "type": "function",
                        "function": {
                            "name": "execute",
                            "arguments": json.dumps({
                                "target": "skill", "skill_key": SKILL_KEY,
                                "input": {"seconds": 0.5},
                            }),
                        },
                    },
                ],
            }
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": "FINAL"}
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    from httpx import MockTransport
    transport = MockTransport(transport_handler)
    local_env["factory"] = partial(
        default_executor_factory,
        model_transport=transport,
        artifact_writer=ArtifactResultWriter(
            local_env["artifact_root"], get_session_factory
        ),
    )
    run_id = await _start_run(local_env)
    await _wait_until(lambda: _status_is(run_id, RunStatus.WAITING_INPUT), timeout=10)
    async with get_session_factory()() as session:
        interrupts = list(
            await session.scalars(
                sa.select(RunInterrupt).where(RunInterrupt.run_id == run_id)
            )
        )
    assert len(interrupts) == 1
    assert await _operation_rows(local_env["tenant"].tenant_id) == []
    assert len(local_env["requests"]) == 1


async def _status_is(run_id: uuid.UUID, status: RunStatus) -> bool:
    return (await _run_row(run_id)).status is status


async def test_local_pre_commit_fence_loss_discards_registered_artifacts(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import local_skill_supervisor as supervisor_module
    from muad_artifact_store import NfsArtifactStore

    tenant = local_env["tenant"]
    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    local_env["configure"](
        tool_input={"seconds": 0.8, "write_output": True}
    )
    seen: dict[str, list[Any]] = {"artifacts": [], "paths": []}

    async def reject_commit(factory, owner, completed, **kwargs):
        async with get_session_factory()() as session:
            rows = list(
                await session.scalars(
                    sa.select(Artifact).where(Artifact.run_id == owner.run_id)
                )
            )
        store = NfsArtifactStore(local_env["artifact_root"])
        seen["artifacts"] = [row.id for row in rows]
        seen["paths"] = [store.resolve(row.storage_key) for row in rows]
        raise supervisor_module.LocalSkillFenceRejected("pre-commit fence lost")

    monkeypatch.setattr(supervisor_module, "commit_local_skill_result", reject_commit)
    run_id = await _start_run(local_env)
    await _wait_until(lambda: _status_is(run_id, RunStatus.WAITING_TOOL), timeout=10)
    await _wait_until(lambda: _supervisor_idle(), timeout=15)
    assert seen["artifacts"], "artifact was registered before the commit fence failed"
    assert seen["paths"] and all(not path.exists() for path in seen["paths"])
    assert await _artifact_rows(tenant.tenant_id, run_id) == []


async def test_supervisor_renews_lease_while_entry_is_completing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_common import TickEntry

    owner = LocalSkillOwner("tenant-a", uuid.uuid4(), "owner-a", 1, uuid.uuid4())
    renewed: list[uuid.UUID] = []

    async def fake_probe(factory, owners):
        return {item.operation_id: LocalSkillProbe(cancel=False) for item in owners}

    async def fake_renew(factory, requests):
        result = {}
        for item, _ in requests:
            renewed.append(item.operation_id)
            result[(item.tenant_id, item.operation_id, item.owner, item.epoch)] = True
        return result

    monkeypatch.setattr(
        "muad_agent_runtime.application.local_skill_supervisor.probe_local_skills_batch",
        fake_probe,
    )
    monkeypatch.setattr(
        "muad_agent_runtime.application.local_skill_supervisor.renew_local_skills_batch",
        fake_renew,
    )

    async def never() -> None:
        await asyncio.Event().wait()

    async def complete(entry, result, error):
        raise AssertionError("not called")

    async def release() -> None:
        return None

    drive = asyncio.create_task(never())
    supervisor = LocalSkillSupervisor(factory_provider=lambda: None)
    entry = LocalSkillEntry(
        owner=owner,
        call_id="call-renew",
        tool_name="execute",
        task=drive,  # type: ignore[arg-type]
        cancel_event=asyncio.Event(),
        ready=asyncio.Event(),
        lease_sec=1.0,
        complete=complete,  # type: ignore[arg-type]
        release=release,
        completing=True,
        next_renew_at=0.0,
    )
    try:
        entry.drive = drive
        supervisor._entries[owner.operation_id] = entry  # noqa: SLF001
        await supervisor._on_tick((TickEntry(owner.operation_id, entry),))  # noqa: SLF001
        assert renewed == [owner.operation_id]
    finally:
        drive.cancel()
        await asyncio.gather(drive, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


async def test_recovery_revalidates_persisted_trust_before_treating_result_final(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_core.sandbox import workspace_layout_from_settings

    tenant = local_env["tenant"]
    run = await _seed_run(tenant, suffix="trust-recovery", with_continuation=True)
    settings = process_settings()
    workspace = workspace_layout_from_settings(settings).workspace_dir(
        tenant_id=tenant.tenant_id,
        user_id=str(tenant.platform_user_id),
        agent_id=str(tenant.agent_id),
    )
    out_dir = workspace / "outputs" / "exec-trust"
    out_dir.mkdir(parents=True, exist_ok=True)
    data = b"trusted-recovery"
    (out_dir / "report.txt").write_bytes(data)
    checksum = "sha256:" + hashlib.sha256(data).hexdigest()
    trust = {
        "execution_id": "exec-trust",
        "workspace_relative_dir": "outputs/exec-trust",
        "registerable": True,
        "reason": "OK",
        "outputs": [
            {
                "relative_path": "report.txt",
                "workspace_relative_path": "outputs/exec-trust/report.txt",
                "size": len(data),
                "checksum": checksum,
                "artifact_id": None,
                "error": None,
            }
        ],
    }
    op = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-trust-recovery",
        input_hash="sha256:" + "d" * 64,
        submission_json={"tool_call_id": "call-trust-recovery", "tool_name": "execute"},
        lease_sec=60,
    )
    owner = LocalSkillOwner(op.tenant_id, op.id, "owner-a", 1, run.id)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
    event_id = await commit_local_skill_result(
        get_session_factory(),
        owner,
        ToolCompletedEvent(
            tool_call_id="call-trust-recovery",
            tool_name="execute",
            status="OK",
            outcome=ToolEventOutcome(business_status="SUCCEEDED", failure_layer="NONE"),
            content='{"ok": true}',
        ),
        trust_facts=trust,
    )
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == op.id)
            .values(
                status=OperationStatus.RUNNING,
                result_event_id=event_id,
                execution_lease_until=sa.func.now() - sa.text("interval '1 second'"),
            )
        )
    _TRUST_REGISTRY.pop((tenant.tenant_id, run.id), None)
    assert await recover_expired_local_skills(get_session_factory()) == 1
    artifacts = await _artifact_rows(tenant.tenant_id, run.id)
    assert len(artifacts) == 1
    assert artifacts[0].metadata_json["workspace_relative_path"] == "outputs/exec-trust/report.txt"


def test_local_skill_suspension_reservations_are_exclusive_and_released() -> None:
    suspension = LocalSkillSuspension(None, None)  # type: ignore[arg-type]
    assert suspension.try_reserve_human("human_question") is True
    assert suspension.human_reserved is True
    assert suspension.try_reserve_local() is False
    assert suspension.try_reserve_human("memory_confirmation") is False
    suspension.release_human("memory_confirmation")
    assert suspension.human_reserved is True
    suspension.release_human("human_question")
    assert suspension.human_reserved is False
    assert suspension.try_reserve_local() is True
    assert suspension.has_staged is True
    assert suspension.try_reserve_human("human_question") is False
    suspension.release_local()
    assert suspension.has_staged is False
    assert suspension.try_reserve_human("memory_confirmation") is True


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_failed_flush_releases_every_staged_skill(failure: type[BaseException]) -> None:
    async def fail_flush() -> None:
        raise failure("flush failed")

    identity = ExecutionIdentity("tenant-a", uuid.uuid4(), "owner-a", 1)
    suspension = LocalSkillSuspension(get_session_factory(), identity, flush_pending=fail_flush)
    ready = [asyncio.Event(), asyncio.Event()]
    aborted: list[str] = []
    for index, signal in enumerate(ready):
        assert suspension.try_reserve_local()
        owner = LocalSkillOwner(identity.tenant_id, uuid.uuid4(), identity.owner, 1, identity.run_id)
        suspension.stage(owner=owner, call_id=str(index), ready=signal, abort=aborted.append)
    assert suspension.suspend_request is not None
    with pytest.raises(failure, match="flush failed"):
        await suspension.suspend(RunnerCheckpoint())
    assert all(signal.is_set() for signal in ready)
    assert aborted == ["LEASE_LOST", "LEASE_LOST"]
    assert suspension.suspend_request is None and not suspension.has_staged
    assert suspension.try_reserve_human("human_question")


async def test_wait_rejects_deleted_conversation_before_checkpoint(tenant: TenantContext) -> None:
    run = await _seed_run(tenant, suffix="deleted-wait")
    factory = get_session_factory()
    async with factory.begin() as session:
        await session.execute(sa.update(Conversation).where(
            Conversation.tenant_id == tenant.tenant_id, Conversation.id == run.conversation_id,
        ).values(is_deleted=True))
    with pytest.raises(ExecutionLeaseLost, match="source missing"):
        await try_wait(factory, ExecutionIdentity.of(run), RunnerCheckpoint())
    async with factory() as session:
        assert await session.scalar(sa.select(RunContinuation.id).where(
            RunContinuation.tenant_id == tenant.tenant_id, RunContinuation.run_id == run.id,
        )) is None


async def test_recovery_stale_result_event_id_does_not_trust_revalidate_outputs(
    local_env: dict[str, Any],
) -> None:
    from muad_agent_core.sandbox import workspace_layout_from_settings

    tenant = local_env["tenant"]
    run = await _seed_run(tenant, suffix="stale-event", with_continuation=True)
    settings = process_settings()
    workspace = workspace_layout_from_settings(settings).workspace_dir(
        tenant_id=tenant.tenant_id,
        user_id=str(tenant.platform_user_id),
        agent_id=str(tenant.agent_id),
    )
    out_dir = workspace / "outputs" / "exec-stale"
    out_dir.mkdir(parents=True, exist_ok=True)
    data = b"stale-event-output"
    (out_dir / "report.txt").write_bytes(data)
    trust = {
        "execution_id": "exec-stale",
        "workspace_relative_dir": "outputs/exec-stale",
        "registerable": True,
        "reason": "OK",
        "outputs": [
            {
                "relative_path": "report.txt",
                "workspace_relative_path": "outputs/exec-stale/report.txt",
                "size": len(data),
                "checksum": "sha256:" + hashlib.sha256(data).hexdigest(),
                "artifact_id": None,
                "error": None,
            }
        ],
    }
    op = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-stale-event",
        input_hash="sha256:" + "e" * 64,
        submission_json={"tool_call_id": "call-stale-event", "tool_name": "execute", "trust": trust},
        lease_sec=60,
    )
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == op.id)
            .values(
                result_event_id=uuid.uuid4(),
                execution_lease_until=sa.func.now() - sa.text("interval '1 second'"),
            )
        )
    assert await recover_expired_local_skills(get_session_factory()) == 1
    async with get_session_factory()() as session:
        row = await session.get(ToolOperation, op.id)
        assert row is not None and row.status is OperationStatus.COMPLETED
        assert row.result_event_id is not None
        event = await session.get(CanonicalEvent, row.result_event_id)
        assert event is not None
        assert event.payload_json["outcome"]["business_status"] == "FAILED"
    assert await _artifact_rows(tenant.tenant_id, run.id) == []


def _precommit_trust(tenant: TenantContext) -> dict[str, object]:
    from muad_agent_core.sandbox import workspace_layout_from_settings

    settings = process_settings()
    workspace = workspace_layout_from_settings(settings).workspace_dir(
        tenant_id=tenant.tenant_id,
        user_id=str(tenant.platform_user_id),
        agent_id=str(tenant.agent_id),
    )
    out_dir = workspace / "outputs" / "exec-precommit"
    out_dir.mkdir(parents=True, exist_ok=True)
    data = b"precommit-output"
    (out_dir / "report.txt").write_bytes(data)
    return {
        "execution_id": "exec-precommit",
        "workspace_relative_dir": "outputs/exec-precommit",
        "registerable": True,
        "reason": "OK",
        "outputs": [
            {
                "relative_path": "report.txt",
                "workspace_relative_path": "outputs/exec-precommit/report.txt",
                "size": len(data),
                "checksum": "sha256:" + hashlib.sha256(data).hexdigest(),
                "artifact_id": None,
                "error": None,
            }
        ],
    }


async def test_recovery_pre_commit_trust_revalidates_verified_workspace_outputs(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    run = await _seed_run(tenant, suffix="pre-commit-trust", with_continuation=True)
    trust = _precommit_trust(tenant)
    op = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-precommit",
        input_hash="sha256:" + "f" * 64,
        submission_json={"tool_call_id": "call-precommit", "tool_name": "execute", "trust": trust},
        lease_sec=60,
    )
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == op.id)
            .values(execution_lease_until=sa.func.now() - sa.text("interval '1 second'"))
        )
    with capture_sql(get_engine()) as statements:
        assert await recover_expired_local_skills(get_session_factory()) == 1
    artifacts = await _artifact_rows(tenant.tenant_id, run.id)
    assert len(artifacts) == 1
    assert artifacts[0].metadata_json["workspace_relative_path"] == "outputs/exec-precommit/report.txt"
    # Recovery selection, publication guard and finalization each lock Conversation before Run.
    reads = [sql for sql in statements if "FROM runtime.run_record" in sql]
    assert len(reads) == 3
    for sql in reads:
        assert sql.index("FOR UPDATE OF conversation") < sql.index("FOR UPDATE OF run_record")
        assert "SKIP LOCKED" not in sql
    assert not any("FROM runtime.run_continuation" in sql for sql in statements)


async def test_finish_entry_releases_workspace_even_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import local_skill_supervisor as supervisor_module

    owner = LocalSkillOwner("tenant-a", uuid.uuid4(), "owner-a", 1, uuid.uuid4())
    released = asyncio.Event()
    stop_task = asyncio.Event()

    async def stubborn() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await stop_task.wait()

    async def complete(entry, result, error):
        raise AssertionError("not called")

    async def release() -> None:
        released.set()

    async def fake_aborted(factory, owner):
        return None

    monkeypatch.setattr(supervisor_module, "record_local_skill_aborted", fake_aborted)
    entry = LocalSkillEntry(
        owner=owner,
        call_id="call-cancel-finish",
        tool_name="execute",
        task=asyncio.create_task(stubborn()),
        cancel_event=asyncio.Event(),
        ready=asyncio.Event(),
        lease_sec=1.0,
        complete=complete,  # type: ignore[arg-type]
        release=release,
    )
    supervisor = LocalSkillSupervisor(factory_provider=lambda: None)
    try:
        task = asyncio.create_task(supervisor._finish_entry(entry, "INTERRUPTED"))  # noqa: SLF001
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not released.is_set(), "still running task must retain workspace"
        stop_task.set()
        await asyncio.wait_for(released.wait(), timeout=1)
        assert entry.task.done()
    finally:
        stop_task.set()
        if not entry.task.done():
            entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


async def test_pending_local_skill_blocks_other_consumable_events_from_ready_and_claim(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    run = await _seed_run(tenant, suffix="pending-local-ready", with_continuation=True)
    claim = ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1)
    operation = await claim_local_skill_operation(
        get_session_factory(),
        claim,
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-pending-ready",
        input_hash="sha256:" + "a" * 64,
        submission_json={"tool_call_id": "call-pending-ready", "tool_name": "execute"},
        lease_sec=60,
    )
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            event_type="TOOL_TASK_ACCEPTED",
            payload={"source_tool_call_id": "call-unrelated-task"},
        )
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run.id)
        assert row is not None
        assert await has_ready(session, row, 0, context_upto_seq=0) is False
    assert await claim_continuation(
        get_session_factory(),
        instance_id="blocked-claim",
        lease_sec=60,
        run_id=run.id,
    ) is None
    # Once the local Skill is no longer pending, the other consumable event wakes the Run.
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(ToolOperation)
            .where(ToolOperation.id == operation.id)
            .values(status=OperationStatus.CANCELLED)
        )
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run.id)
        assert row is not None
        statements: list[str] = []

        def count_sql(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        connection = (await session.connection()).sync_connection
        sa.event.listen(connection, "before_cursor_execute", count_sql)
        try:
            assert await has_ready(session, row, 0, context_upto_seq=0) is True
        finally:
            sa.event.remove(connection, "before_cursor_execute", count_sql)
        assert len(statements) == 1


async def test_local_skill_supervisor_db_timeouts_degrade_and_record_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import local_skill_supervisor as supervisor_module

    owner = LocalSkillOwner("tenant-timeout", uuid.uuid4(), "owner-a", 1, uuid.uuid4())
    never = asyncio.Event()

    async def hanging_probe(*args, **kwargs):
        await never.wait()
        return {}

    async def hanging_renew(*args, **kwargs):
        await never.wait()
        return {}

    async def complete(entry, result, error):
        raise AssertionError("not called")

    async def release() -> None:
        return None

    monkeypatch.setattr(supervisor_module, "probe_local_skills_batch", hanging_probe)
    monkeypatch.setattr(supervisor_module, "renew_local_skills_batch", hanging_renew)
    monkeypatch.setattr(supervisor_module, "LOCAL_SKILL_PROBE_TIMEOUT_SEC", 0.03)
    monkeypatch.setattr(supervisor_module, "LOCAL_SKILL_RENEW_TIMEOUT_SEC", 0.03)
    probe_failed_before = _metric_value(
        "local_skill_supervisor_total", {"kind": "probe", "status": "TIMEOUT"}
    )
    renew_failed_before = _metric_value(
        "local_skill_supervisor_total", {"kind": "renew", "status": "TIMEOUT"}
    )
    task = asyncio.create_task(asyncio.sleep(60))
    entry = LocalSkillEntry(
        owner=owner,
        call_id="call-timeout",
        tool_name="execute",
        task=task,  # type: ignore[arg-type]
        cancel_event=asyncio.Event(),
        ready=asyncio.Event(),
        lease_sec=60.0,
        complete=complete,  # type: ignore[arg-type]
        release=release,
    )
    supervisor = LocalSkillSupervisor(factory_provider=lambda: None)
    try:
        started = time.monotonic()
        await asyncio.wait_for(supervisor._probe([entry]), timeout=0.5)  # noqa: SLF001
        assert time.monotonic() - started < 0.4
        assert supervisor.probe_failures == 1
        assert entry.cancel_reason is None
        assert (
            _metric_value(
                "local_skill_supervisor_total", {"kind": "probe", "status": "TIMEOUT"}
            )
            == probe_failed_before + 1
        )

        entry.next_renew_at = 0.0
        started = time.monotonic()
        await asyncio.wait_for(supervisor._renew_due([entry]), timeout=0.5)  # noqa: SLF001
        assert time.monotonic() - started < 0.4
        assert supervisor.renew_failures == 1
        assert entry.next_renew_at > 0
        assert entry.cancel_reason is None
        assert (
            _metric_value(
                "local_skill_supervisor_total", {"kind": "renew", "status": "TIMEOUT"}
            )
            == renew_failed_before + 1
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


async def test_cancelled_completion_discards_registered_output_and_result_artifacts(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    artifact_root = local_env["artifact_root"]
    run = await _seed_run(tenant, suffix="cancel-complete")
    operation = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-cancel-complete",
        input_hash="sha256:" + "b" * 64,
        submission_json={"tool_call_id": "call-cancel-complete", "tool_name": "execute"},
        lease_sec=60,
    )
    owner = LocalSkillOwner(operation.tenant_id, operation.id, "owner-a", 1, run.id)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
    artifact_ids = [uuid.uuid4(), uuid.uuid4()]
    paths = [
        artifact_root / f"outbound/{run.id}/{artifact_ids[0]}/v1",
        artifact_root / f"tools/{tenant.tenant_id}/{run.id}/{artifact_ids[1]}/result.bin",
    ]
    async with get_session_factory()() as session, session.begin():
        for item, path, artifact_type, metadata in (
            (
                artifact_ids[0],
                paths[0],
                "OUTPUT",
                {"workspace_relative_path": "outputs/exec-cancel-complete/report.txt"},
            ),
            (
                artifact_ids[1],
                paths[1],
                "TOOL_RESULT",
                {"tool_call_id": "call-cancel-complete"},
            ),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"artifact")
            session.add(
                Artifact(
                    id=item,
                    tenant_id=tenant.tenant_id,
                    run_id=run.id,
                    conversation_id=run.conversation_id,
                    agent_id=tenant.agent_id,
                    user_id=tenant.platform_user_id,
                    artifact_type=artifact_type,
                    storage_key=path.relative_to(artifact_root).as_posix(),
                    media_type="text/plain",
                    size=8,
                    checksum="sha256:" + "a" * 64,
                    metadata_json=metadata,
                )
            )
    started = asyncio.Event()

    async def complete(entry, result, error):
        started.set()
        await asyncio.Event().wait()

    async def release() -> None:
        return None

    entry = LocalSkillEntry(
        owner=owner,
        call_id="call-cancel-complete",
        tool_name="execute",
        task=asyncio.create_task(asyncio.sleep(0)),
        cancel_event=asyncio.Event(),
        ready=asyncio.Event(),
        lease_sec=60.0,
        complete=complete,  # type: ignore[arg-type]
        release=release,
        execution_id="exec-cancel-complete",
    )
    supervisor = LocalSkillSupervisor(factory_provider=get_session_factory)
    try:
        task = asyncio.create_task(
            supervisor._complete_and_commit(entry, None, None)  # noqa: SLF001
        )
        await asyncio.wait_for(started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert entry.cancel_reason == "SHUTDOWN"
        assert await _artifact_rows(tenant.tenant_id, run.id) == []
        assert all(not path.exists() for path in paths)
    finally:
        if not entry.task.done():
            entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


async def test_renew_local_skill_completed_operation_is_not_marked_lease_lost(
    local_env: dict[str, Any],
) -> None:
    tenant = local_env["tenant"]
    run = await _seed_run(tenant, suffix="renew-completed")
    operation = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id="call-renew-completed",
        input_hash="sha256:" + "c" * 64,
        submission_json={"tool_call_id": "call-renew-completed", "tool_name": "execute"},
        lease_sec=60,
    )
    owner = LocalSkillOwner(operation.tenant_id, operation.id, "owner-a", 1, run.id)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
    await commit_local_skill_result(
        get_session_factory(),
        owner,
        ToolCompletedEvent(
            tool_call_id="call-renew-completed",
            tool_name="execute",
            status="OK",
            outcome=ToolEventOutcome(
                business_status="SUCCEEDED", failure_layer="NONE"
            ),
            content='{"ok": true}',
        ),
    )
    renewed = await renew_local_skills_batch(
        get_session_factory(), [(owner, 60.0)]
    )
    assert renewed[(tenant.tenant_id, operation.id, "owner-a", 1)] is True


async def _commit_entry(
    tenant: TenantContext,
    *,
    suffix: str,
    artifact_root: Path,
    artifact_ids: list[uuid.UUID],
    completed: ToolCompletedEvent,
    trust_facts: dict[str, Any] | None = None,
    exit_reason: str = "COMPLETED",
):
    from muad_agent_runtime.application.local_skill_supervisor import LocalSkillCompletion

    run = await _seed_run(tenant, suffix=suffix)
    operation = await claim_local_skill_operation(
        get_session_factory(),
        ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
        actor_user_id=tenant.platform_user_id,
        source_tool_call_id=completed.tool_call_id,
        input_hash="sha256:" + uuid.uuid4().hex[:64].ljust(64, "a"),
        submission_json={"tool_call_id": completed.tool_call_id, "tool_name": "execute"},
        lease_sec=60,
    )
    owner = LocalSkillOwner(operation.tenant_id, operation.id, "owner-a", 1, run.id)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status=RunStatus.WAITING_TOOL, lease_owner=None, lease_until=None)
        )
    paths = {}
    if artifact_ids:
        async with get_session_factory()() as session, session.begin():
            for index, artifact_id in enumerate(artifact_ids):
                path = artifact_root / f"outbound/{run.id}/{artifact_id}/v1"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f"artifact-{index}".encode())
                paths[artifact_id] = path
                session.add(
                    Artifact(
                        id=artifact_id,
                        tenant_id=tenant.tenant_id,
                        run_id=run.id,
                        conversation_id=run.conversation_id,
                        agent_id=tenant.agent_id,
                        user_id=tenant.platform_user_id,
                        artifact_type=(
                            "TOOL_RESULT"
                            if suffix == "ack-lost" and index == len(artifact_ids) - 1
                            else "OUTPUT"
                        ),
                        storage_key=path.relative_to(artifact_root).as_posix(),
                        media_type="text/plain",
                        size=path.stat().st_size,
                        checksum="sha256:" + uuid.uuid4().hex[:64].ljust(64, "b"),
                        metadata_json=(
                            {"tool_call_id": completed.tool_call_id}
                            if suffix == "ack-lost" and index == len(artifact_ids) - 1
                            else {
                                "workspace_relative_path": f"outputs/{suffix}/report-{index}.txt"
                            }
                        ),
                    )
                )
    completion = LocalSkillCompletion(
        completed=completed,
        preview="ok",
        artifact_id=None,
        trust_facts=trust_facts or {},
        exit_reason=exit_reason,
        artifact_ids=tuple(artifact_ids),
    )

    async def complete(entry, result, error):
        return completion

    async def release() -> None:
        return None

    entry = LocalSkillEntry(
        owner=owner,
        call_id=completed.tool_call_id,
        tool_name="execute",
        task=asyncio.create_task(asyncio.sleep(0)),
        cancel_event=asyncio.Event(),
        ready=asyncio.Event(),
        lease_sec=60.0,
        complete=complete,  # type: ignore[arg-type]
        release=release,
        execution_id=suffix,
    )
    supervisor = LocalSkillSupervisor(factory_provider=get_session_factory)
    return run, operation, entry, supervisor, paths


async def test_commit_ack_lost_after_commit_preserves_multi_artifacts_and_external_result(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import local_skill_supervisor as supervisor_module
    from muad_contracts import ToolEventArtifact

    tenant = local_env["tenant"]
    artifact_root = local_env["artifact_root"]
    output_ids = [uuid.uuid4(), uuid.uuid4()]
    result_id = uuid.uuid4()
    all_ids = [*output_ids, result_id]
    completed = ToolCompletedEvent(
        tool_call_id="call-ack-lost",
        tool_name="execute",
        status="OK",
        outcome=ToolEventOutcome(business_status="SUCCEEDED", failure_layer="NONE"),
        content='{"ok": true}',
        artifacts=[
            ToolEventArtifact(
                artifact_id=str(output_ids[0]),
                role="OUTPUT",
                media_type="text/plain",
                filename="a.txt",
            ),
            ToolEventArtifact(
                artifact_id=str(output_ids[1]),
                role="OUTPUT",
                media_type="text/plain",
                filename="b.txt",
            ),
            ToolEventArtifact(
                artifact_id=str(result_id),
                role="RESULT",
                media_type="application/json",
                filename="result.bin",
            ),
        ],
    )
    trust = {
        "execution_id": "exec-ack-lost",
        "workspace_relative_dir": "outputs/exec-ack-lost",
        "registerable": True,
        "reason": "OK",
        "outputs": [
            {
                "relative_path": f"report-{index}.txt",
                "workspace_relative_path": f"outputs/exec-ack-lost/report-{index}.txt",
                "artifact_id": str(artifact_id),
            }
            for index, artifact_id in enumerate(output_ids)
        ],
    }
    run, operation, entry, supervisor, paths = await _commit_entry(
        tenant,
        suffix="ack-lost",
        artifact_root=artifact_root,
        artifact_ids=all_ids,
        completed=completed,
        trust_facts=trust,
    )
    original = supervisor_module.commit_local_skill_result

    async def ack_lost(factory, owner, completed_event, **kwargs):
        await original(factory, owner, completed_event, **kwargs)
        raise RuntimeError("commit acknowledgement lost")

    async def unexpected_fallback(target):
        raise AssertionError("verified commit must not run fallback commit")

    monkeypatch.setattr(supervisor_module, "commit_local_skill_result", ack_lost)
    monkeypatch.setattr(supervisor, "_commit_fallback", unexpected_fallback)
    try:
        try:
            reason = await supervisor._complete_and_commit(entry, None, None)  # noqa: SLF001
        except RuntimeError:
            reason = "RAISED"
        assert reason == "COMPLETED"
        assert operation.result_event_id is None
        refreshed = await _operation_rows(tenant.tenant_id)
        assert refreshed[0].status is OperationStatus.COMPLETED
        assert refreshed[0].result_event_id is not None
        rows = await _artifact_rows(tenant.tenant_id, run.id)
        assert {row.id for row in rows} == set(all_ids)
        assert all(path.exists() for path in paths.values())
        async with get_session_factory()() as session:
            event = await session.get(CanonicalEvent, refreshed[0].result_event_id)
            assert event is not None and event.payload_json["status"] == "OK"
    finally:
        if not entry.task.done():
            entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


async def test_unverifiable_commit_preserves_artifacts_and_skips_fallback_commit(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import local_skill_supervisor as supervisor_module

    tenant = local_env["tenant"]
    artifact_root = local_env["artifact_root"]
    output_id = uuid.uuid4()
    completed = ToolCompletedEvent(
        tool_call_id="call-unverified",
        tool_name="execute",
        status="OK",
        outcome=ToolEventOutcome(business_status="SUCCEEDED", failure_layer="NONE"),
        content='{"ok": true}',
    )
    run, operation, entry, supervisor, paths = await _commit_entry(
        tenant,
        suffix="unverified",
        artifact_root=artifact_root,
        artifact_ids=[output_id],
        completed=completed,
        trust_facts={"execution_id": "exec-unverified"},
    )
    calls = 0

    async def failed_commit(factory, owner, completed_event, **kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("database connection lost")

    async def unknown_verify(factory, owner):
        return "UNKNOWN"

    monkeypatch.setattr(supervisor_module, "commit_local_skill_result", failed_commit)
    monkeypatch.setattr(supervisor_module, "verify_local_skill_commit", unknown_verify)
    try:
        reason = await supervisor._complete_and_commit(entry, None, None)  # noqa: SLF001
        assert reason == "FAILED"
        assert calls == 1, "unknown commit outcome must not retry or overwrite with fallback"
        rows = await _artifact_rows(tenant.tenant_id, run.id)
        assert {row.id for row in rows} == {output_id}
        assert paths[output_id].exists()
        async with get_session_factory()() as session:
            refreshed = await session.get(ToolOperation, operation.id)
            assert refreshed is not None and refreshed.result_event_id is None
    finally:
        if not entry.task.done():
            entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


async def test_cancelled_commit_after_success_preserves_artifacts(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application import local_skill_supervisor as supervisor_module

    tenant = local_env["tenant"]
    artifact_root = local_env["artifact_root"]
    output_id = uuid.uuid4()
    completed = ToolCompletedEvent(
        tool_call_id="call-cancel-ack",
        tool_name="execute",
        status="OK",
        outcome=ToolEventOutcome(business_status="SUCCEEDED", failure_layer="NONE"),
        content='{"ok": true}',
    )
    run, operation, entry, supervisor, paths = await _commit_entry(
        tenant,
        suffix="cancel-ack",
        artifact_root=artifact_root,
        artifact_ids=[output_id],
        completed=completed,
        trust_facts={"execution_id": "exec-cancel-ack"},
    )
    original = supervisor_module.commit_local_skill_result

    async def commit_then_cancel(factory, owner, completed_event, **kwargs):
        await original(factory, owner, completed_event, **kwargs)
        raise asyncio.CancelledError()

    monkeypatch.setattr(supervisor_module, "commit_local_skill_result", commit_then_cancel)
    try:
        reason = await supervisor._complete_and_commit(entry, None, None)  # noqa: SLF001
        assert reason == "COMPLETED"
        rows = await _artifact_rows(tenant.tenant_id, run.id)
        assert {row.id for row in rows} == {output_id}
        assert paths[output_id].exists()
        async with get_session_factory()() as session:
            refreshed = await session.get(ToolOperation, operation.id)
            assert refreshed is not None and refreshed.result_event_id is not None
    finally:
        if not entry.task.done():
            entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        await supervisor._batcher.aclose()  # noqa: SLF001


def _add_referenced_artifacts(
    session: AsyncSession, tenant: TenantContext, run: RunRecord, paths: dict[uuid.UUID, Path],
    artifact_root: Path, payload_id: uuid.UUID,
) -> None:
    for item, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"artifact")
        session.add(
            Artifact(
                id=item,
                tenant_id=tenant.tenant_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                agent_id=tenant.agent_id,
                user_id=tenant.platform_user_id,
                artifact_type="OUTPUT",
                storage_key=path.relative_to(artifact_root).as_posix(),
                media_type="text/plain",
                size=8,
                checksum="sha256:" + uuid.uuid4().hex[:64].ljust(64, "c"),
                metadata_json={
                    "workspace_relative_path": f"outputs/exec-refs/{item}.txt"
                },
            )
        )
    session.add(
        CanonicalEvent(
            tenant_id=tenant.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            seq=1,
            event_type="TOOL_CALL",
            payload_json={"artifacts": [{"artifact_id": str(payload_id)}]},
        )
    )


async def test_discard_preserves_artifacts_referenced_in_payload_or_trust(
    local_env: dict[str, Any],
) -> None:
    from muad_agent_runtime.application.attachments.output_service import (
        discard_local_completion_artifacts,
    )

    tenant = local_env["tenant"]
    artifact_root = local_env["artifact_root"]
    run = await _seed_run(tenant, suffix="refs")
    payload_id, trust_id, removable_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ids = [payload_id, trust_id, removable_id]
    paths = {
        item: artifact_root / f"outbound/{run.id}/{item}/v1" for item in ids
    }
    async with get_session_factory()() as session, session.begin():
        _add_referenced_artifacts(session, tenant, run, paths, artifact_root, payload_id)
        operation = await claim_local_skill_operation(
            get_session_factory(),
            ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
            actor_user_id=tenant.platform_user_id,
            source_tool_call_id="call-refs",
            input_hash="sha256:" + "e" * 64,
            submission_json={
                "tool_call_id": "call-refs",
                "tool_name": "execute",
                "trust": {"outputs": [{"artifact_id": str(trust_id)}]},
            },
            lease_sec=60,
        )
        del operation

    with capture_sql(get_engine()) as statements:
        await discard_local_completion_artifacts(
            get_session_factory,
            artifact_root,
            tenant_id=tenant.tenant_id,
            run_id=run.id,
            artifact_ids=tuple(ids),
        )
    assert [sql.split()[0] for sql in statements] == ["SELECT", "SELECT", "DELETE"]
    assert "LIKE" not in statements[1].upper()
    remaining = {row.id for row in await _artifact_rows(tenant.tenant_id, run.id)}
    assert remaining == {payload_id, trust_id}
    assert paths[payload_id].exists() and paths[trust_id].exists()
    assert not paths[removable_id].exists()


async def test_local_lease_timer_stops_task_without_a_database_tick() -> None:
    import time
    from unittest.mock import AsyncMock

    entry = LocalSkillEntry(
        owner=LocalSkillOwner("tenant", uuid.uuid4(), "owner", 1, uuid.uuid4()),
        call_id="deadline", tool_name="execute", task=asyncio.create_task(asyncio.sleep(60)),
        cancel_event=asyncio.Event(), ready=asyncio.Event(), lease_sec=0.06,
        complete=AsyncMock(), release=AsyncMock(),
    )
    entry.drive = asyncio.create_task(asyncio.sleep(1))
    try:
        entry.arm_lease(time.monotonic())
        await asyncio.wait_for(entry.cancel_event.wait(), timeout=0.5)
        assert entry.cancel_reason == "LEASE_LOST"
        assert entry.task.cancelled()
    finally:
        entry.drive.cancel()
        await asyncio.gather(entry.task, entry.drive, return_exceptions=True)


async def test_local_wait_does_not_consume_task_capacity(local_env: dict[str, Any]) -> None:
    from muad_agent_runtime.application.async_tools.operations import _capacity
    from muad_api import AppError
    from muad_contracts import AsyncToolPolicy

    run = await _seed_run(local_env["tenant"], suffix="quota")
    operation = await claim_local_skill_operation(
        get_session_factory(), ExecutionIdentity(run.tenant_id, run.id, "owner-a", 1),
        actor_user_id=run.user_id, source_tool_call_id="local",
        input_hash="sha256:" + "a" * 64, submission_json={}, lease_sec=60,
    )
    policy = AsyncToolPolicy(pending_operation_limit=1)
    async with get_session_factory()() as session:
        await _capacity(session, run, policy)
        row = await session.get(ToolOperation, operation.id)
        assert row is not None
        row.operation_kind = OperationKind.TASK
        row.execution_owner = row.execution_epoch = row.execution_lease_until = None
        await session.flush()
        with pytest.raises(AppError) as exc:
            await _capacity(session, run, policy)
        assert str(exc.value.code) == "TOOL_OPERATION_CAPACITY_EXCEEDED"


async def test_output_fence_rejects_epoch_change_after_file_staging(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import skill_tools
    from muad_agent_runtime.application.attachments.output_service import OutputArtifactWriter

    local_env["monkeypatch"].setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    local_env["configure"](tool_input={"seconds": 0.8, "write_output": True})
    checked = asyncio.Event()
    published = asyncio.Event()
    original = skill_tools.lock_local_output

    async def lose_epoch(session, owner, call_id):
        async with get_session_factory().begin() as other:
            row = await other.get(ToolOperation, owner.operation_id)
            row.execution_epoch += 1
        checked.set()
        await original(session, owner, call_id)

    async def publish(*args, **kwargs):
        published.set()
        raise AssertionError("expired execution published output")

    monkeypatch.setattr(skill_tools, "lock_local_output", lose_epoch)
    monkeypatch.setattr(OutputArtifactWriter, "_publish_staged_for_attempt", publish)
    run_id = await _start_run(local_env)
    await asyncio.wait_for(checked.wait(), timeout=10)
    await _wait_until(lambda: _supervisor_idle(), timeout=10)
    assert not published.is_set()
    assert await _artifact_rows(local_env["tenant"].tenant_id, run_id) == []


async def test_expired_during_publish_never_commits_output(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application import skill_tools

    tenant = local_env["tenant"]
    monkeypatch.setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    local_env["configure"](tool_input={"seconds": 0.6, "write_output": True})
    guard = skill_tools.lock_local_output
    publish = OutputArtifactWriter._publish_staged_for_attempt
    observed: list[uuid.UUID] = []
    published = asyncio.Event()

    async def shorten(session, owner, call_id):
        async with get_session_factory().begin() as txn:
            await txn.execute(sa.update(ToolOperation).where(
                ToolOperation.id == owner.operation_id,
            ).values(execution_lease_until=sa.func.clock_timestamp() + timedelta(milliseconds=250)))
        return await guard(session, owner, call_id)

    async def delayed_publish(*args, **kwargs):
        await asyncio.sleep(0.4)
        await publish(*args, **kwargs)
        published.set()

    async def observe_cleanup(*args, **kwargs):
        async with get_session_factory()() as db:
            observed.extend(await db.scalars(sa.select(Artifact.id).where(
                Artifact.tenant_id == tenant.tenant_id,
            )))

    monkeypatch.setattr(skill_tools, "lock_local_output", shorten)
    monkeypatch.setattr(OutputArtifactWriter, "_publish_staged_for_attempt", delayed_publish)
    monkeypatch.setattr(LocalSkillSupervisor, "_discard_entry_artifacts", observe_cleanup)
    run_id = await _start_run(local_env)
    await asyncio.wait_for(published.wait(), timeout=8)
    await _wait_until(_supervisor_idle)
    assert not observed
    assert not await _artifact_rows(tenant.tenant_id, run_id)
    assert not any(path.is_file() for path in (local_env["artifact_root"] / "outbound").rglob("*"))


@pytest.mark.parametrize("changed", [False, True], ids=["registered", "changed-before-registration"])
async def test_local_skill_persists_recovery_facts_before_registration_and_only_actual_outcome(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    tenant_id = local_env["tenant"].tenant_id
    monkeypatch.setenv("LOCAL_SKILL_INLINE_GRACE_MS", "120")
    reset_settings_cache()
    local_env["configure"](tool_input={"seconds": 0.6, "write_output": True})
    register = SkillOutputArtifactRegistrar.register_skill_output
    observed: list[ToolOperation] = []

    async def observe(
        registrar: SkillOutputArtifactRegistrar, output: OutputFile, *, workspace_relative_path: str,
        guard: RegistrationGuard | None = None,
    ) -> str:
        observed.extend(await _operation_rows(tenant_id))
        if changed:
            output.path.write_bytes(b"report-BODY")
        return await register(registrar, output, workspace_relative_path=workspace_relative_path, guard=guard)

    monkeypatch.setattr(SkillOutputArtifactRegistrar, "register_skill_output", observe)
    with capture_sql(get_engine()) as statements:
        run_id = await _start_run(local_env)
        await _wait_until(lambda: _operation_completed(tenant_id))
    writes = [
        sql for sql in statements if "UPDATE runtime.tool_operation SET" in sql and "submission_json" in sql
    ]
    assert len(writes) == 2 and "result_event_id" not in writes[0] and "result_event_id" in writes[1]
    before, = observed
    after, = await _operation_rows(tenant_id)
    assert before.id == after.id and before.result_event_id is None and after.result_event_id is not None
    trust = before.submission_json["trust"]
    assert isinstance(trust, dict) and trust["registerable"] is True
    facts = {
        "relative_path": "report.txt",
        "workspace_relative_path": f"outputs/{trust['execution_id']}/report.txt",
        "size": len(b"report-body"),
        "checksum": "sha256:" + hashlib.sha256(b"report-body").hexdigest(),
    }
    assert trust["outputs"] == [facts]
    artifacts = await _artifact_rows(tenant_id, run_id)
    assert len(artifacts) == (0 if changed else 1)
    outcome = {"error": "ARTIFACT_WRITE_FAILED"} if changed else {"artifact_id": str(artifacts[0].id)}
    assert after.submission_json["trust"] == {**trust, "outputs": [{**facts, **outcome}]}


async def test_local_skill_without_outputs_uses_only_final_trust_write(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from muad_agent_runtime.application import skill_tools

    prewrite = AsyncMock(wraps=skill_tools.persist_local_skill_trust)
    monkeypatch.setattr(skill_tools, "persist_local_skill_trust", prewrite)
    _script_tool_rounds(local_env, [["small"]])
    run_id = await _start_run(local_env)
    await _resume_after_skills(local_env, run_id, 1)
    prewrite.assert_not_awaited()
    operation, = await _operation_rows(local_env["tenant"].tenant_id)
    assert operation.submission_json["trust"]["outputs"] == []
    assert operation.submission_json["trust"]["registerable"] is True


async def test_delayed_round_prepare_failure_keeps_every_body(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.tools.result_budget import derive_tool_result_budget
    from muad_agent_runtime.application.async_tools.materialization import materialize_local_round

    run = await _seed_run(local_env["tenant"], suffix="batch-rollback")
    writer = ArtifactResultWriter(local_env["artifact_root"], get_session_factory)
    events = {
        uuid.uuid4(): dict(tool_name="execute", tool_call_id=name, content=name * 10000)
        for name in ("a", "b")
    }
    written: list[Path] = []
    original = writer._write_immutable

    def fail_second(path: Path, data: bytes) -> None:
        if written:
            raise OSError("storage failure")
        original(path, data)
        written.append(path)

    monkeypatch.setattr(writer, "_write_immutable", fail_second)
    results = await materialize_local_round(
        get_session_factory(), run, events, writer, derive_tool_result_budget(), 262144,
    )
    assert written and not written[0].exists()
    assert results == {str(key): value["content"] for key, value in events.items()}


async def test_expired_scan_skips_bad_head_and_closes_deleted_run(
    local_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.async_tools import local_skill_wait as recovery

    tenant = local_env["tenant"]
    factory = get_session_factory()
    ids = []
    for index in range(2):
        run = await _seed_run(tenant, suffix=f"scan-{index}")
        op = await claim_local_skill_operation(
            factory, ExecutionIdentity(tenant.tenant_id, run.id, "owner-a", 1),
            actor_user_id=run.user_id, source_tool_call_id="expired",
            input_hash="sha256:" + "b" * 64, submission_json={}, lease_sec=60,
        )
        ids.append(op.id)
        async with factory.begin() as session:
            row = await session.get(ToolOperation, op.id)
            row.execution_lease_until = datetime.now(UTC) - timedelta(seconds=10-index)
            source = await session.get(RunRecord, run.id)
            source.is_deleted = True
    original = recovery._recover_expired_one

    async def fail_first(factory, candidate, now):
        if candidate.id == ids[0]:
            raise ValueError("bad head")
        return await original(factory, candidate, now)

    monkeypatch.setattr(recovery, "_recover_expired_one", fail_first)
    cursor = recovery.RecoveryCursor()
    assert await recover_expired_local_skills(factory, limit=1, cursor=cursor) == 0
    assert await recover_expired_local_skills(factory, limit=1, cursor=cursor) == 1
    async with factory() as session:
        closed = await session.get(ToolOperation, ids[1])
        assert closed.status == OperationStatus.FAILED
        assert closed.error_code == "LOCAL_SKILL_RUN_MISSING"
