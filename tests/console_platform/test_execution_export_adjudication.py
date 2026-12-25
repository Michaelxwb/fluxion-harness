"""TASK-013：任务详情导出的 tool_calls 段渲染审核列（decision/ref/hash/detail）。"""

from __future__ import annotations

from muad_console_platform.application.execution_export_view import (
    _adjudication_detail,
    _tool_calls,
)
from muad_console_platform.infrastructure.repositories.execution_export_repository import (
    ExecutionExportBundle,
    ExportSection,
)


def _bundle(*rows: dict) -> ExecutionExportBundle:
    return ExecutionExportBundle(
        kind="task",
        record={},
        sections={"runtime.tool_call_audit": ExportSection(status="ok", rows=rows)},
        database_snapshot={},
    )


def test_tool_calls_renders_adjudication_columns() -> None:
    row = {
        "id": "a1",
        "tool_call_id": "41c2a75e",
        "tool_name": "skill",
        "tool_kind": "SKILL",
        "status": "DENY",
        "error_code": "COMMAND_BLOCKED",
        "task_id": "41c2a75e",
        "args_preview_json": {"command": "echo hi"},
        "adjudication_decision": "review",
        "adjudicator_ref": "mcp:cmdinspect@1",
        "final_command_hash": "fh",
        "diagnostic_json": {
            "adjudication": {
                "decision": "review",
                "mode": "ENFORCE",
                "on_unavailable": "REQUIRE_HUMAN",
            }
        },
    }

    calls = _tool_calls(_bundle(row))

    assert len(calls) == 1
    call = calls[0]
    assert call["status"] == "DENY"
    assert call["error_code"] == "COMMAND_BLOCKED"
    assert call["adjudication_decision"] == "review"
    assert call["adjudicator_ref"] == "mcp:cmdinspect@1"
    assert call["final_command_hash"] == "fh"
    assert call["adjudication_detail"] == {
        "decision": "review",
        "mode": "ENFORCE",
        "on_unavailable": "REQUIRE_HUMAN",
    }


def test_adjudication_detail_parses_string_diagnostic() -> None:
    # DB 驱动可能把 jsonb 读成字符串；渲染应解析后取审核段，坏 JSON 返回 None 不抛错。
    assert _adjudication_detail('{"adjudication": {"decision": "allow"}}') == {
        "decision": "allow"
    }
    assert _adjudication_detail("not-json") is None
    assert _adjudication_detail(None) is None
