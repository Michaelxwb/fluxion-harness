"""BL-AGT-25 checks the actual tool/event/request projections without a live provider."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from muad_agent_core.agent import recovery
from muad_agent_core.model.openai_provider import OpenAICompatibleProvider
from muad_agent_core.model.provider import ModelMessage, ModelRequest
from muad_agent_core.skill import SkillExecutionResult, SkillExecutionStatus
from muad_agent_core.tools import ToolCall
from muad_agent_core.tools.result import completed_event, completed_from_result
from muad_agent_core.tools.result_budget import ToolResultBudget, preview_head_tail
from muad_agent_runtime.application.async_tools.materialization import materialize_local_round
from muad_agent_runtime.application.attachments.tool_results import ArtifactResultWriter, reference_payload
from muad_agent_runtime.application.context_builder import _history_entries, _paired_tool_results
from muad_agent_runtime.application.execution_checkpoint import _window_failure
from muad_agent_runtime.application.run_events import stored_event_payload
from muad_agent_runtime.application.skill_tools import _skill_tool_result
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, RunRecord
from muad_agent_worker.worker.agentic_skills import _result_text
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = [pytest.mark.no_datastore, pytest.mark.contract]


def _diagnostic(marker: str) -> str:
    nested = json.dumps({"api_key": marker, "region": "east", "input_tokens": 321})
    error = {"code": "DIAGNOSTIC", "message": f"api_key={marker}", "retryable": False}
    return json.dumps({"diagnostic": nested}) + "\n" + json.dumps({"ok": False, "error": error})


def _check_stderr(content: str) -> None:
    first, second = json.loads(content)["stderr"].splitlines()
    assert json.loads(json.loads(first)["diagnostic"]) == {
        "api_key": "***", "region": "east", "input_tokens": 321,
    }
    assert json.loads(second)["error"]["code"] == "DIAGNOSTIC"


def test_new_results_keep_business_output_and_mask_diagnostics_before_storage() -> None:
    marker = uuid4().hex
    business = json.dumps({"api_key": uuid4().hex})
    result = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED, exit_code=1, stdout=business, stderr=_diagnostic(marker),
    )
    for tool in (_skill_tool_result(result, ()), _result_text(result)):
        assert json.loads(tool.content)["stdout"] == business
        _check_stderr(tool.content)
        assert tool.outcome.error_message == "api_key=***"
        assert marker not in tool.content
        completed = completed_from_result(ToolCall("c", "execute"), tool, "OK")
        payload = completed_event(completed).model_dump(mode="json", exclude_none=True)
        payload["preview"] = tool.content
        stored = stored_event_payload("TOOL_CALL", payload, None)
        assert marker not in json.dumps(stored)


def test_unreadable_stderr_is_not_evidence_of_a_completed_operation() -> None:
    raw = "[" * 10_000 + '{"api_key":"private"}' + "]" * 10_000
    result = SkillExecutionResult(status=SkillExecutionStatus.FAILED, exit_code=1, stderr=raw)
    for tool in (_skill_tool_result(result, ()), _result_text(result)):
        assert json.loads(tool.content)["stderr"] == "***"
        assert not tool.outcome.control.outcome_known


def _wire_content(messages: tuple[ModelMessage, ...], marker: str) -> str:
    request = ModelRequest(model_id="test", messages=messages)
    wire = OpenAICompatibleProvider.request_payload(request, "test", "https://example.invalid")
    assert marker not in json.dumps(wire)
    return str(wire["messages"][-1]["content"])


@pytest.mark.parametrize("external", [False, True])
def test_replaying_unsafe_history_masks_only_diagnostics_without_mutating_source(external: bool) -> None:
    marker, business = uuid4().hex, uuid4().hex
    raw = json.dumps({"stdout": f"api_key={business}", "stderr": _diagnostic(marker)})
    run, artifact = uuid4(), uuid4()
    ref: dict[str, JsonValue] = {
        "artifact_id": str(artifact), "size": len(raw), "checksum": "sha256:test", "preview": raw,
    }
    payload = {
        "tool_name": "execute", "tool_call_id": "c", "state": "COMPLETED",
        "content": reference_payload(ref) if external else raw, "preview": raw,
        "outcome": {"business_status": "FAILED", "error_message": f"api_key={marker}"},
    }
    events = [
        CanonicalEvent(id=uuid4(), seq=1, run_id=run, event_type="ASSISTANT_TURN",
                       payload_json={"tool_calls": [{"id": "c", "name": "execute"}]}),
        CanonicalEvent(id=uuid4(), seq=2, run_id=run, event_type="TOOL_CALL_STARTED",
                       payload_json={"name": "execute", "tool_call_id": "c", "source": "SKILL"}),
        CanonicalEvent(id=uuid4(), seq=3, run_id=run, event_type="TOOL_CALL",
                       artifact_id=artifact if external else None, payload_json=payload),
    ]
    paired = _paired_tool_results(events, {artifact: ref} if external else {})
    runtime = tuple(message for _, message in _history_entries(events, paired))
    worker = recovery.fold_events([
        {"event_type": event.event_type, "payload": event.payload_json} for event in events
    ])
    for history in (runtime, recovery.history_messages(worker)):
        text = _wire_content(history, marker)
        content = json.loads(text)["artifact"]["preview"] if external else text
        assert json.loads(content)["stdout"] == f"api_key={business}"
        _check_stderr(content)
    completed = worker.calls[0].completed
    assert completed and completed.error_message == "api_key=***"
    assert _window_failure(payload, payload["outcome"]).message == "api_key=***"
    assert marker in str(ref["preview"]) and marker in payload["content"]


@pytest.mark.parametrize("plain", [False, True])
def test_clipped_preview_still_masks_a_diagnostic_when_the_stderr_key_is_missing(plain: bool) -> None:
    marker = uuid4().hex
    stderr = "y" * 300 + f" api_key={marker}" if plain else _diagnostic(marker)
    content = json.dumps({"status": "FAILED", "stdout": "x" * 3000, "stderr": stderr})
    preview = preview_head_tail(content, head_bytes=128, tail_bytes=128)
    assert marker in preview and "stderr" not in preview and "diagnostic" not in preview
    events = [
        CanonicalEvent(seq=1, event_type="ASSISTANT_TURN",
                       payload_json={"tool_calls": [{"id": "c", "name": "execute"}]}),
        CanonicalEvent(id=uuid4(), seq=2, event_type="TOOL_CALL",
                       payload_json={"tool_call_id": "c", "preview": preview}),
    ]
    assert marker not in str(_paired_tool_results(events, {})[1]["c"].content)
    ref: dict[str, JsonValue] = {
        "artifact_id": str(uuid4()), "size": len(content), "checksum": "sha256:test", "preview": preview,
    }
    wrapped = _paired_tool_results(events, {events[1].id: ref})[1]["c"].content
    assert isinstance(wrapped, str)
    assert marker not in wrapped and "***" in json.loads(wrapped)["artifact"]["preview"]


async def test_large_result_and_delayed_round_fallback_are_both_safe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    marker, event_id = uuid4().hex, uuid4()
    result = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED, exit_code=1, stderr=_diagnostic(marker), stdout="x" * 10_000,
    )
    content = _skill_tool_result(result, ()).content
    writer = ArtifactResultWriter(tmp_path)
    prepared = await writer.prepare_round(
        tenant_id="test", conversation_id=uuid4(), run_id=uuid4(), results=[("c", "execute", content)],
        preview_head_bytes=1024, preview_tail_bytes=1024,
    )
    stored = (tmp_path / prepared.rows[0].storage_key).read_text()
    assert marker not in stored and marker not in json.dumps(prepared.references)
    _check_stderr(stored)
    unsafe = json.dumps({"stderr": result.stderr, "stdout": result.stdout})
    # An unbound session fails before DB access. Old delayed events must stay safe on inline rollback.
    restored = await materialize_local_round(
        async_sessionmaker(), RunRecord(id=uuid4(), tenant_id="test"),
        {event_id: {"tool_name": "execute", "tool_call_id": "c", "content": unsafe}},
        writer, ToolResultBudget(1024, 1024, 64, 64), 1024,
    )
    assert "local_round_externalization_failed" in caplog.text
    assert marker not in restored[str(event_id)]
    _check_stderr(restored[str(event_id)])
