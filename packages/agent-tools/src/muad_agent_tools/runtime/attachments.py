"""Runtime attachment contracts. Storage, ownership and delivery remain with the host."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath

from muad_agent_core.tools import (
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolHandler,
    static_write_targets,
)
from muad_contracts.tool_runtime import ToolRetrySafety

from ..shared.attachments import (
    ATTACHMENT_DIRECTION_INVALID,
    ATTACHMENT_LIMIT_INVALID,
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_OFFSET_INVALID,
    ATTACHMENT_PATH_INVALID,
    ATTACHMENT_QUERY_INVALID,
    ATTACHMENT_SCOPE_INVALID,
    ATTACHMENT_TYPE_UNSUPPORTED,
    DEFAULT_OFFSET,
    MAX_TEXT_CHARS,
    WORKSPACE_INPUT_HINT,
    AttachmentToolError,
    require_int,
)

READ_WORKSPACE_FILE_TOOL = "read_workspace_file"
SAVE_ATTACHMENT_TO_WORKSPACE_TOOL = "save_attachment_to_workspace"
WRITE_ARTIFACT_TOOL = "write_artifact"
SEARCH_ATTACHMENT_TOOL = "search_attachment"
LIST_ATTACHMENTS_TOOL = "list_attachments"
APPEND_ARTIFACT_TOOL = "append_artifact"
DELIVER_ARTIFACT_TOOL = "deliver_artifact"

READ_WORKSPACE_FILE_DESCRIPTION = (
    "Read a text file from the current workspace by its workspace-relative path. This is a "
    "read-only check: it never executes a command, so it is the safe way to inspect a file after "
    "an unknown write before deciding whether another operation is needed. Long files come back "
    "one segment at a time; pass the returned cursor to continue. "
    "After interruption read this task's saved progress summary without rerunning the command. "
    "Use only verified script counts for each verdict. If missing or inconsistent, report the "
    "breakdown as unknown. Never tally rows by eye or infer counts from row numbers."
)
SAVE_ATTACHMENT_TO_WORKSPACE_DESCRIPTION = (
    "把本次会话里的一个附件另存到当前 agent 的 workspace 路径。"
    "只接受 workspace 相对路径；同内容已存在时直接复用，不重复写。"
)
SEARCH_ATTACHMENT_DESCRIPTION = (
    "Use for examples of a case-sensitive literal in extracted text. Matches do not overlap. "
    "Set limit to the requested number of examples. Return snippets, character offsets and the "
    "reported more-results status. If exhausted, the count is exact even when it equals limit. "
    "A miss only describes this text and cannot establish a business outcome."
)
LIST_ATTACHMENTS_DESCRIPTION = (
    "List the files you can currently address: files the user sent, files you produced earlier, "
    "and internal tool results. Tool results are internal artifacts, not user attachments; use "
    "scope=conversation and direction=inbound to find a previous upload when the user refers "
    "back to it or sends instructions after uploading. Prefer current attachments. Never replace "
    "a missing current attachment with an older one. If ambiguous, ask by filename, size or "
    "known sending order, never by ID. When the user explicitly asks for files produced by a scheduled or "
    "background task execution (for example \"send me the last run's result\"), pass scope=task "
    "with that task_id, then call deliver_artifact for the files the user asked to receive. "
    "Task outputs are normally delivered by the task delivery pipeline; deliver_artifact will "
    "not send one again unless force=true."
)
DELIVER_ARTIFACT_DESCRIPTION = (
    "Send a file to the user you are talking to. This covers both files you produced in this run "
    'and files the user sent into this conversation (you can hand one back, e.g. "send me that '
    'image again"). Writing a file does NOT send it — call this when the user should actually '
    "receive it. Internal tool results are refused unless the user explicitly asks for one; "
    "in that case set allow_internal=true. Honor the user's requested output format. Otherwise "
    "choose an artifact that suits the actual data and its intended use. Deliver an existing "
    "artifact_id or the workspace-relative path of a file generated directly from the full result. "
    "Verify that it opens and matches the requested scope. If you only have a truncated preview, "
    "recover the original safely or label the result partial. If the complete result fits the "
    "chat reply and the user did not ask for a file, respond directly in text. If it exceeds the "
    "reply limit or needs an artifact, deliver the artifact in this run, then give one short final "
    "reply explaining its contents, scope, and actual delivery status. Do not send a separate preview."
)
APPEND_ARTIFACT_DESCRIPTION = (
    "Append more text to a file you produced earlier in this run. Use it to build a long document "
    "across several turns, since a single reply has a length limit."
)
#: 单次搜索返回的命中条数上限（与 `limit` 的字符语义无关，故另设常量）
DEFAULT_SEARCH_HITS = 5
MAX_SEARCH_HITS = 20
WRITE_ARTIFACT_DESCRIPTION = (
    "Write complete Markdown text as a file and return its attachment id. "
    "For another output type, produce it with an appropriate skill or workspace program and "
    "use deliver_artifact with its artifact_id or workspace-relative path."
)

#: 枚举范围：本次 Run 内 / 整个会话（缺省会话——历史引用被裁掉的附件靠它找回）
SCOPE_RUN = "run"
SCOPE_CONVERSATION = "conversation"
#: 当前 user + agent 的跨会话历史（历史产出检索）。
SCOPE_AGENT = "agent"
#: 指定一次任务执行（含定时执行）的产物；必须同时给 `task_id`。
SCOPE_TASK = "task"
SCOPES = frozenset({SCOPE_RUN, SCOPE_CONVERSATION, SCOPE_AGENT, SCOPE_TASK})
SCOPE_DEFAULT = SCOPE_CONVERSATION
#: 方向：用户发来的 / Agent 自产（缺省不限）
DIRECTION_INBOUND = "inbound"
DIRECTION_OUTBOUND = "outbound"
DIRECTION_INTERNAL = "internal"
DIRECTIONS = frozenset({DIRECTION_INBOUND, DIRECTION_OUTBOUND, DIRECTION_INTERNAL})
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 50


def _artifact_write_targets(arguments: Mapping[str, object]) -> frozenset[str]:
    artifact_id = arguments.get("artifact_id")
    if isinstance(artifact_id, str) and artifact_id:
        return frozenset({f"artifact:{artifact_id}"})
    return frozenset({"artifact"})


def read_workspace_file_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=READ_WORKSPACE_FILE_TOOL,
        description=READ_WORKSPACE_FILE_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_TEXT_CHARS},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
        # Same as read_attachment: this content is the answer the model must read.
        externalizable_result=False,
    )


def _workspace_save_write_targets(arguments: Mapping[str, object]) -> frozenset[str]:
    """`save_attachment_to_workspace` 声明的写入目标（workspace 相对路径）。"""
    raw = arguments.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return frozenset()
    try:
        relative = PurePosixPath(raw.strip())
    except ValueError:
        # NUL 等非法路径在 PurePosixPath 构造期就抛 ValueError。
        return frozenset()
    if relative.is_absolute() or ".." in relative.parts:
        return frozenset()
    return frozenset({relative.as_posix()})


def save_attachment_to_workspace_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL,
        description=SAVE_ATTACHMENT_TO_WORKSPACE_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {"artifact_id": {"type": "string"}, "path": {"type": "string"}},
            "required": ["artifact_id", "path"],
            "additionalProperties": False,
        },
        effect=ToolEffect.WRITE,
        write_targets=_workspace_save_write_targets,
        handler=handler,
        capabilities=frozenset({ToolCapability.WORKSPACE}),
    )


def search_attachment_definition(handler: ToolHandler, *, workspace_inputs: bool = False) -> ToolDefinition:
    return ToolDefinition(
        name=SEARCH_ATTACHMENT_TOOL,
        description=SEARCH_ATTACHMENT_DESCRIPTION + (WORKSPACE_INPUT_HINT if workspace_inputs else ""),
        input_schema={
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_HITS},
            },
            "required": ["artifact_id", "query"],
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
        # 同 `read_attachment`：命中片段同样是"要给模型读的正文"。被外置的后果更隐蔽——
        # 模型会以为自己搜到了、只是内容"很短"。
        externalizable_result=False,
    )


def list_attachments_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=LIST_ATTACHMENTS_TOOL,
        description=LIST_ATTACHMENTS_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": sorted(SCOPES)},
                "task_id": {
                    "type": "string",
                    "description": "Task execution id; only valid with scope=task.",
                },
                "direction": {"type": "string", "enum": sorted(DIRECTIONS)},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_LIMIT},
                "offset": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
    )


def append_artifact_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=APPEND_ARTIFACT_TOOL,
        description=APPEND_ARTIFACT_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {"artifact_id": {"type": "string"}, "content": {"type": "string"}},
            "required": ["artifact_id", "content"],
            "additionalProperties": False,
        },
        effect=ToolEffect.WRITE,
        write_targets=_artifact_write_targets,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
    )


def deliver_artifact_definition(
    handler: ToolHandler, *, resource: str,
    operation_key: Callable[[Mapping[str, object]], str | None],
) -> ToolDefinition:
    return ToolDefinition(
        name=DELIVER_ARTIFACT_TOOL,
        description=DELIVER_ARTIFACT_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string"},
                "path": {"type": "string"},
                "allow_internal": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Set true only when the user explicitly asks to send an internal "
                        "tool result."
                    ),
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Set true only when the user explicitly asks to re-send a task "
                        "file that was already delivered."
                    ),
                },
            },
            "additionalProperties": False,
        },
        effect=ToolEffect.WRITE,
        retry_safety=ToolRetrySafety.IDEMPOTENT,
        write_targets=static_write_targets(resource),
        write_operation_key=operation_key,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_DELIVER}),
    )


def write_artifact_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=WRITE_ARTIFACT_TOOL,
        description=WRITE_ARTIFACT_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {"content": {"type": "string"}, "filename": {"type": "string"}},
            "required": ["content"],
            "additionalProperties": False,
        },
        effect=ToolEffect.WRITE,
        write_targets=static_write_targets("artifact"),
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
    )


def list_window(arguments: Mapping[str, object]) -> tuple[int, int]:
    """把枚举入参归一成 `(offset, limit)`；越界**一律拒绝**（不夹紧）。

    与 `read_attachment` 的 `limit` 同口径——同一个概念两套行为，模型学不会。
    """
    offset = require_int(arguments, "offset", DEFAULT_OFFSET, ATTACHMENT_OFFSET_INVALID)
    limit = require_int(arguments, "limit", DEFAULT_LIST_LIMIT, ATTACHMENT_LIMIT_INVALID)
    if offset < 0:
        raise AttachmentToolError(ATTACHMENT_OFFSET_INVALID, f"offset 不能为负：{offset}")
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise AttachmentToolError(ATTACHMENT_LIMIT_INVALID, f"limit 必须在 1..{MAX_LIST_LIMIT} 之间：{limit}")
    return offset, limit


def task_id_argument(value: object) -> uuid.UUID:
    """`scope=task` 的 execution 标识：必填且必须是 UUID；非法入参显式拒绝。"""
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        raise AttachmentToolError(
            ATTACHMENT_SCOPE_INVALID, "task scope requires a task_id"
        )
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError) as exc:
        raise AttachmentToolError(
            ATTACHMENT_SCOPE_INVALID, f"task_id must be a valid UUID：{value!r}"
        ) from exc


def list_filters(arguments: Mapping[str, object]) -> tuple[str, object, str | None]:
    scope = arguments.get("scope", SCOPE_DEFAULT)
    if not isinstance(scope, str) or scope not in SCOPES:
        raise AttachmentToolError(ATTACHMENT_SCOPE_INVALID, f"scope 只能是 {sorted(SCOPES)}：{scope!r}")
    task_id = arguments.get("task_id")
    if scope != SCOPE_TASK and task_id is not None:
        raise AttachmentToolError(
            ATTACHMENT_SCOPE_INVALID, "task_id is only valid with scope=task"
        )
    direction = arguments.get("direction")
    if direction is not None and (not isinstance(direction, str) or direction not in DIRECTIONS):
        raise AttachmentToolError(
            ATTACHMENT_DIRECTION_INVALID,
            f"direction 只能是 {sorted(DIRECTIONS)}：{direction!r}",
        )
    return scope, task_id, direction


def search_arguments(arguments: Mapping[str, object]) -> tuple[str, int]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query:
        raise AttachmentToolError(ATTACHMENT_QUERY_INVALID, "query 必填且为非空字符串")
    limit = require_int(arguments, "limit", DEFAULT_SEARCH_HITS, ATTACHMENT_LIMIT_INVALID)
    if limit < 1 or limit > MAX_SEARCH_HITS:
        raise AttachmentToolError(
            ATTACHMENT_LIMIT_INVALID, f"limit 必须在 1..{MAX_SEARCH_HITS} 之间：{limit}"
        )
    return query, limit


def artifact_content(arguments: Mapping[str, object]) -> str:
    content = arguments.get("content")
    if not isinstance(content, str) or not content:
        raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, "content 必填且为非空字符串")
    return content


def append_arguments(arguments: Mapping[str, object]) -> tuple[uuid.UUID, str]:
    content = artifact_content(arguments)
    raw_id = arguments.get("artifact_id")
    try:
        artifact_id = uuid.UUID(str(raw_id))
    except (ValueError, TypeError):
        raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "附件不存在或不可访问") from None
    return artifact_id, content


def delivery_target(arguments: Mapping[str, object]) -> tuple[object, object]:
    artifact_id = arguments.get("artifact_id")
    path = arguments.get("path")
    if (artifact_id is None) == (path is None):
        raise AttachmentToolError(
            ATTACHMENT_PATH_INVALID, "exactly one of artifact_id or path is required"
        )
    return artifact_id, path
