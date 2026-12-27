"""Capability-based execute entry shared by Run and Task hosts."""
from __future__ import annotations

import json
from collections.abc import Mapping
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


def platform_keys(raw: object, *, skill: bool) -> tuple[str, ...]:
    if (not isinstance(raw, list) or not skill and not raw
            or any(not isinstance(k, str) or not k.strip() for k in raw)):
        if skill:
            raise ToolError("SKILL_PLATFORMS_INVALID", "Invalid Skill platforms", retryable=False)
        raise ToolError("COMMON_VALIDATION_ERROR", "platforms must be a non-empty list of keys")
    return tuple(dict.fromkeys(k.strip() for k in raw))


def skill_platform_keys(frontmatter: Mapping[str, object]) -> tuple[str, ...]:
    return platform_keys(frontmatter.get("platforms", []), skill=True)


def _normalized(arguments: Mapping[str, object]) -> dict[str, object]:
    args = dict(arguments)
    if "platforms" in args:
        args["platforms"] = list(platform_keys(args["platforms"], skill=False))
    if isinstance(key := args.get("skill_key"), str):
        args["skill_key"] = key.strip()
    return args


def execute_definition(
    *, skill: ToolHandler | None, workspace: ToolHandler | None, draft: ToolHandler | None = None,
    platforms: bool, multi_tool: bool = False,
    workspace_target: str, manifests: Mapping[str, Mapping[str, object]],
    workspace_platforms: tuple[str, ...] = (),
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
        return await handlers[target](_normalized(arguments), call=call)

    def write_targets(arguments: Mapping[str, object]) -> frozenset[str]:
        args = _normalized(arguments)
        target = args.get("target")
        if target == "workspace":
            selected = args.get("platforms")
            keys = selected if platforms and isinstance(selected, list) else workspace_platforms
            return frozenset({workspace_target, *(f"platform:{key}" for key in keys)})
        if target == "draft":
            draft = args.get("draft_id")
            name = draft.strip() if isinstance(draft, str) else ""
            return frozenset({f"draft:{name}" if name else "draft"})
        if target == "skill" and isinstance(key := args.get("skill_key"), str) and key:
            keys = skill_platform_keys(manifests.get(key, {}))
            return frozenset({f"skill:{key}", *(f"platform:{name}" for name in keys)})
        return frozenset({"execute"})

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
            "Use target=skill with skill_key, JSON input and optional literal argv. "
            "SYNC accepts timeout_sec. Before ASYNC, summarize resolved arguments and get "
            "confirmation via ask_user. After approval execute immediately and do not ask for "
            "another confirmation even if adding optional defaults. ASYNC returns a background task receipt. "
            "Results reach the task center and conversation. Invalid arguments are fixable "
            "before task creation. For instructions-only or MCP-only skills, use load_skill "
            "and call their MCP tools directly. "
            "A skill's scripts can use session-manager get-state for platforms in its manifest."
        ),
        "draft": (
            "Test a draft copy with target=draft, draft_id and command. "
            "Writes are revision-checked. SKILL_DATA_DIR persists and reset_data clears draft test data. "
            "SKILL_OUTPUT_DIR is temporary."
        ),
        "workspace": (
            "Call execute directly with target=workspace and command. The platform handles "
            "required approvals. Do not ask for pre-approval. Files persist across this "
            "user's runs for the agent. Write complete artifacts in the requested file format. "
            "Bound stdout and use the file if output is truncated."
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
            "Check session status via the workspace CLI with "
            f'target=workspace and command="{SESSION_MANAGER_LIST_COMMAND}". '
            "Omit platforms to check all authorized sessions or pass the requested keys. "
            "Report each status. For a state file or explicit refresh, pass platforms and run "
            "session-manager get-state --platform <key> or session-manager refresh --platform <key>."
        )
    if "draft" in targets and "workspace" in targets:
        parts.append("Never write under skill-drafts/ in workspace.")
    parts.append(
        "Check business results even if the command exits successfully. Use suggested corrections "
        "that match the request. Explain unresolved errors and avoid repeating the failed call unchanged. "
        "If the outcome is unknown, keep the receipt and check status before retrying."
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
