"""Runtime task detail/answer tools and Worker pending_human projection."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from muad_agent_core.tools import ToolCall, ToolRegistry
from muad_agent_runtime.application.task_tools import (
    BackgroundTaskToolSet,
    TaskToolError,
    _task_detail,
    _task_summary,
)
from muad_agent_tools.runtime.tasks import ANSWER_TASK_TOOL
from muad_api.activity_messages import activity_messages
from muad_contracts import ResolvedAgent

WAITING_HUMAN = "WAITING_HUMAN"


def _context(run_id: uuid.UUID | None = None):
    return SimpleNamespace(
        tenant_id="tenant-1",
        actor_user_id=uuid.uuid4(),
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="agent", revision=1, instructions="", runtime_config={}
        ),
        source_run_id=run_id,
        trace_id="trace-1",
        locale="zh-CN",
        chat_bijection=None,
    )


class _Client:
    def __init__(self, execution_id: uuid.UUID | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self._execution_id = execution_id

    async def respond_human(self, **kwargs):
        self.calls.append(kwargs)
        execution_id = self._execution_id or kwargs["expected_task_id"]
        return {
            "interaction_id": str(kwargs["interaction_id"]),
            "status": "RESOLVED",
            "execution_id": str(execution_id),
            "execution_status": "QUEUED",
        }


def _toolset(client: _Client, *, run_id: uuid.UUID | None = None) -> BackgroundTaskToolSet:
    return BackgroundTaskToolSet(
        client=client,  # type: ignore[arg-type]
        context=_context(run_id),
        skills=(),
    )


def test_detail_keeps_pending_human_but_list_summary_does_not() -> None:
    payload = {
        "task_id": "task-1",
        "status": WAITING_HUMAN,
        "wait_kind": "HUMAN",
        "pending_human": {
            "interaction_id": "interaction-1",
            "question": "选择客户",
            "input_schema": {"type": "object"},
            "deadline_at": "2026-12-04T10:00:00+00:00",
        },
    }

    activity = activity_messages("en-US")
    detail = _task_detail(payload, activity)
    assert detail["pending_human"]["interaction_id"] == "interaction-1"
    assert "pending_human" not in _task_summary(payload, activity)


async def test_answer_task_calls_worker_respond_with_stable_identity() -> None:
    client = _Client()
    run_id = uuid.uuid4()
    interaction_id = uuid.uuid4()
    toolset = _toolset(client, run_id=run_id)
    registry = ToolRegistry()
    toolset.register(registry)
    definition = registry.get(ANSWER_TASK_TOOL)
    assert definition is not None and definition.handler is not None

    task_id = uuid.uuid4()
    arguments = {
        "interaction_id": str(interaction_id),
        "task_id": str(task_id),
        "response": {"answer": "客户 A"},
    }
    result = await definition.handler(
        arguments, call=ToolCall(call_id="call-1", name=ANSWER_TASK_TOOL, arguments=arguments)
    )
    payload = json.loads(result.content)

    assert payload["execution_status"] == "QUEUED"
    assert client.calls[0]["interaction_id"] == interaction_id
    assert client.calls[0]["expected_task_id"] == task_id
    assert client.calls[0]["response"] == {"answer": "客户 A"}
    assert client.calls[0]["idempotency_key"] == f"answer:{run_id}:call-1"


async def test_answer_task_rejects_cross_task_identity() -> None:
    client = _Client(execution_id=uuid.uuid4())
    toolset = _toolset(client, run_id=uuid.uuid4())
    registry = ToolRegistry()
    toolset.register(registry)
    definition = registry.get(ANSWER_TASK_TOOL)
    assert definition is not None and definition.handler is not None

    arguments = {
        "interaction_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
        "response": {"answer": "x"},
    }
    with pytest.raises(TaskToolError) as error:
        await definition.handler(
            arguments, call=ToolCall(call_id="call-2", name=ANSWER_TASK_TOOL, arguments=arguments)
        )
    assert error.value.code == "COMMON_VALIDATION_ERROR"
    assert "task_id does not match" in error.value.message
