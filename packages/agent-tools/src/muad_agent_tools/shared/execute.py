"""Capability-based execute entry shared by Run and Task hosts."""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from muad_agent_core.sandbox import WorkspaceQuotaWarning, WorkspaceShellResult, quota_warning_text
from muad_agent_core.tools import (
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolHandler,
    ToolResult,
    shell_outcome,
)
from muad_contracts import DEFAULT_TOOL_RETRY_SAFETY, ToolRetrySafety
from muad_contracts.skill_invocation import MAX_SKILL_ARGV_ITEMS

SESSION_MANAGER_LIST_COMMAND = "session-manager list-platforms"
_CAPS = {"skill": ToolCapability.SKILL_EXECUTE, "workspace": ToolCapability.WORKSPACE,
         "draft": ToolCapability.DRAFT}


def _fields(multi_tool: bool, platforms: bool) -> dict[str, set[str]]:
    fields = {
        "skill": {"target", "skill_key", "input", "argv", "timeout_sec"},
        "workspace": {"target", "command", "cwd", "timeout_sec"},
        "draft": {"target", "draft_id", "command", "cwd", "timeout_sec", "reset_data"},
    }
    if multi_tool:
        fields["skill"].add("tool")
    if platforms:
        fields["workspace"].add("platforms")
    return fields


def _schema(targets: Mapping[str, set[str]], multi_tool: bool) -> dict[str, object]:
    string = {"type": "string"}
    required_string = {**string, "minLength": 1} if multi_tool else string
    argv: dict[str, object] = {"type": "array", "items": string}
    if not multi_tool:
        argv.update(maxItems=MAX_SKILL_ARGV_ITEMS, description=(
            "Script arguments in order, preserving spaces and repeated flags as separate items."
        ))
    props = {
        "target": {"type": "string", "enum": list(targets)},
        "skill_key": required_string, "tool": required_string, "input": {"type": "object"},
        "argv": argv, "draft_id": string, "command": required_string, "cwd": required_string,
        "timeout_sec": {"type": "number", "exclusiveMinimum": 0}, "reset_data": {"type": "boolean"},
        "platforms": {"type": "array", "items": string, "minItems": 1},
    }
    keys = set().union(*targets.values())
    return {"type": "object", "required": ["target"], "additionalProperties": False,
            "properties": {k: v for k, v in props.items() if k in keys}}


def execute_definition(
    *, skill: ToolHandler | None, workspace: ToolHandler | None, draft: ToolHandler | None = None,
    platforms: bool, multi_tool: bool = False,
    write_targets: Callable[[Mapping[str, Any]], frozenset[str]],
    retry_safety: ToolRetrySafety = DEFAULT_TOOL_RETRY_SAFETY,
) -> ToolDefinition:
    handlers = {k: h for k, h in (("skill", skill), ("draft", draft), ("workspace", workspace))
                if h is not None}
    if not handlers:
        raise ValueError("execute needs an enabled target")
    fields = _fields(multi_tool, platforms)
    targets = {k: fields[k] for k in handlers}

    async def dispatch(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        target = arguments.get("target")
        if not isinstance(target, str) or target not in targets:
            raise ToolError("COMMON_VALIDATION_ERROR", f"Available execution targets: {', '.join(targets)}")
        extra = sorted(set(arguments) - targets[target])
        if extra:
            raise ToolError(
                "COMMON_VALIDATION_ERROR",
                f"parameters do not match execution target: target={target} cannot use "
                f"{', '.join(extra)}; accepted: {', '.join(sorted(targets[target]))}",
            )
        args = dict(arguments)
        if "platforms" in args:
            keys = args["platforms"]
            if not isinstance(keys, list) or not keys or any(
                not isinstance(k, str) or not k.strip() for k in keys
            ):
                raise ToolError("COMMON_VALIDATION_ERROR", "platforms must be a non-empty list of keys")
            args["platforms"] = list(dict.fromkeys(k.strip() for k in keys))
        return await handlers[target](args, call=call)

    return ToolDefinition(
        name="execute", input_schema=_schema(targets, multi_tool), effect=ToolEffect.EXTERNAL,
        description=_execute_description(targets, platform_sessions=platforms, multi_tool=multi_tool),
        handler=dispatch, write_targets=write_targets, retry_safety=retry_safety,
        capabilities=frozenset(_CAPS[k] for k in targets),
    )


def _execute_description(
    targets: Mapping[str, set[str]], *, platform_sessions: bool, multi_tool: bool
) -> str:
    descriptions = {
        "skill": (
            "Execute a skill with target=skill, skill_key, JSON input and optional literal argv. "
            "SYNC skills accept timeout_sec. ASYNC skills return a background task receipt; "
            "their results appear in the task center and are delivered to the conversation. "
            "For an ASYNC skill, present the resolved argument summary and ask the user to "
            "confirm with ask_user before calling execute; call it only after the user agrees. "
            "Once the user has confirmed the summary, call execute immediately; do not ask for "
            "another confirmation, even if you fill in optional defaults. "
            "Invalid arguments return a fixable error before any task is created. "
            "For instructions-only or MCP-only skills, load the skill and use its MCP tools directly. "
            "A skill's scripts can use session-manager get-state for platforms in its manifest."
        ),
        "draft": (
            "Test a draft copy with target=draft, draft_id and command. "
            "Writes are revision-checked. SKILL_DATA_DIR persists and reset_data clears draft test data. "
            "SKILL_OUTPUT_DIR is temporary."
        ),
        "workspace": (
            "Run a command in the user's workspace with target=workspace and command. "
            "Call execute directly to run the command; do NOT use ask_user to pre-confirm "
            "whether to run it—the platform automatically triggers human review when the "
            "command needs approval. "
            "Workspace files are shared across this user's runs for the agent. "
            "For a complete user artifact, write the desired format directly to a workspace file. "
            "Keep stdout bounded and use the generated file when stdout is truncated."
        ),
    }
    if multi_tool:
        descriptions["skill"] = (
            "Execute a frozen skill with target=skill, skill_key, optional JSON input and literal argv. "
            "Use tool only for multi-tool skills. For instructions-only skills use load_skill and MCP tools."
        )
        descriptions["workspace"] += " Write deliverables under $SKILL_OUTPUT_DIR for automatic registration."
    parts = [descriptions[target] for target in targets]
    if "workspace" in targets and platform_sessions:
        parts.append(
            "session-manager is a workspace CLI. For a platform session status request, call "
            f'execute with target=workspace and command="{SESSION_MANAGER_LIST_COMMAND}". '
            "Omit platforms to check all authorized sessions. "
            "If the user names platforms, pass those keys. "
            "Report each platform's status. For a state file or an explicit refresh, pass platforms and "
            "run session-manager get-state --platform <key> or session-manager refresh --platform <key>."
        )
    if "draft" in targets and "workspace" in targets:
        parts.append("Test draft code with target=draft. Do not write under skill-drafts/ in workspace.")
    parts.append(
        "Tool output may report a failure even when the command exits successfully. "
        "Use a corrected invocation supplied by a tool error when it serves the user's request. "
        "Explain unresolved failures to the user and avoid repeating the failed call unchanged."
    )
    parts.append("Platform access is fail-closed. Do not output credentials.")
    return " ".join(parts)


def workspace_result(
    result: WorkspaceShellResult, locale: str | None, *,
    outputs: list[Mapping[str, object]] | None = None, file_limit: int | None = None,
) -> ToolResult:
    payload: dict[str, Any] = {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exit_code,
        "duration_ms": result.duration_ms,
        "changed_files": list(result.changed_files[:file_limit]),
        "output_truncated": result.output_truncated,
    }
    if outputs is not None:
        payload.update(output_dir=result.output_dir, outputs=outputs)
    platform_sessions = getattr(result, "platform_sessions", None)
    if platform_sessions:
        payload["platform_sessions"] = platform_sessions
    warning = getattr(result, "quota_warning", None)
    if isinstance(warning, WorkspaceQuotaWarning):
        payload["quota_warning"] = quota_warning_text(warning, locale)
    return ToolResult(
        content=json.dumps(payload, ensure_ascii=False),
        outcome=shell_outcome(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            output_truncated=result.output_truncated,
        ),
    )
