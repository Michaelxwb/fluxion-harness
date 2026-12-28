"""附件读取工具：`read_attachment` 与 `view_image`（设计 API-06 / AD-4-B）。

**类型无关、入口无关**：抽取落在 agent 侧，任何入口落进 artifact 的东西都能读（企微附件、
Console 上传、skill 产出）。渠道层因此不必背内容理解。

**为什么 `view_image` 要追加一条 user 消息**：历史轮次的图片只留文本引用（AD-3-B），模型想
重看得主动取用；而 OpenAI 协议的 **tool 角色不能携带图像块** —— 只能由运行时在工具结果之后
补一条带图像块的 user 消息。这是 `ToolDefinition.follow_up_messages` 存在的唯一理由。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, Literal

import sqlalchemy as sa
from muad_agent_core.sandbox import WORKSPACE_DRAFT_ENTRIES
from muad_agent_core.skill import OutputFile, checksum_file
from muad_agent_core.tools import (
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    static_write_targets,
)
from muad_agent_core.tools.outcome import (
    DeliveryFact,
    not_applicable_outcome,
    unconfirmed_delivery_outcome,
)
from muad_agent_tools.ports import DeliveryOutcome, DeliveryReceipt, ExportArtifactSource
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_DIRECTION_INVALID,
    ATTACHMENT_LIMIT_INVALID,
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_OFFSET_INVALID,
    ATTACHMENT_PATH_INVALID,
    ATTACHMENT_QUERY_INVALID,
    ATTACHMENT_SCOPE_INVALID,
    ATTACHMENT_TOO_LARGE,
    ATTACHMENT_TYPE_UNSUPPORTED,
    ATTACHMENT_WRITE_UNAVAILABLE,
    DEFAULT_OFFSET,
    MAX_READ_BYTES,
    MAX_TEXT_CHARS,
    AttachmentExtractor,
    AttachmentReadTools,
    AttachmentToolError,
    ResolvedAttachment,
    TextCursor,
    decode_cursor,
    encode_cursor,
    load_attachment_bytes,
    read_text_segment,
    resolve_file_attachment,
    validate_text_window,
)
from muad_artifact_store import NfsArtifactStore
from muad_common import process_settings
from muad_contracts import (
    DeliveryRouteInput,
    delivery_target_key,
    is_local_stream_channel,
    web_surface_channels_from_settings,
)
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_contracts.tool_runtime import ToolRetrySafety
from muad_logging import get_logger
from muad_message_delivery import run_artifact_key
from sqlalchemy.dialects.postgresql import JSONB

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.gateway_delivery_client import (
    GatewayDeliveryClient,
)
from ...infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    MessageDelivery,
    RunRecord,
)
from ...metrics import record_document_parse
from ..delivery_lease import delivery_policy_from_settings
from ..message_delivery import (
    MessageDeliveryPayload,
    MessageDeliveryService,
    enqueue_message_delivery,
)
from ..message_delivery_pump import (
    GatewayMessageDeliverySender,
    MessageDeliveryIntent,
    deliver_registered_now,
)
from .inbound import INBOUND_DOCUMENT, INBOUND_IMAGE, INBOUND_OTHER
from .output_service import (
    AGENT_OUTPUT_ARTIFACT_TYPE,
    MAX_OUTPUT_BYTES,
    OutputArtifactError,
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
)
from .publication import PublicationError, publish_artifact_to_conversation
from .reference import artifact_kind, attachment_ref
from .task_artifacts import task_owner_predicate, task_scope_predicate
from .tool_results import TOOL_RESULT_ARTIFACT_TYPE

READ_WORKSPACE_FILE_TOOL = "read_workspace_file"
WRITE_ARTIFACT_TOOL = "write_artifact"
SEARCH_ATTACHMENT_TOOL = "search_attachment"
LIST_ATTACHMENTS_TOOL = "list_attachments"
APPEND_ARTIFACT_TOOL = "append_artifact"
#: 交付工具的**名字**在本任务就要用到（写出的返回值要告诉模型怎么把产物交出去）。
#: 工具本身由 TASK-006 注册；名字只在这里定义一次，避免两处各写一个字符串。
DELIVER_ARTIFACT_TOOL = "deliver_artifact"
#: 把 chat 附件（artifact）字节落成本地 workspace 文件，供技能用 `--file` 上传。
SAVE_ATTACHMENT_TO_WORKSPACE_TOOL = "save_attachment_to_workspace"

#: 入站产物类型（封闭集合，定义在入站落库模块里）。方向判定按**类型**而不是按 run_id 是否存在——
#: 后台任务的自产产物 `run_id` 为空，用"有没有 run"判方向会把它误判成入站。
INBOUND_ARTIFACT_TYPES = (INBOUND_DOCUMENT, INBOUND_IMAGE, INBOUND_OTHER)

READ_WORKSPACE_FILE_DESCRIPTION = (
    "Read a text file from the current workspace by its workspace-relative path. This is a "
    "read-only check: it never executes a command, so it is the safe way to inspect a file after "
    "an unknown write before deciding whether another operation is needed. Long files come back "
    "one segment at a time; pass the returned cursor to continue."
)
SEARCH_ATTACHMENT_DESCRIPTION = (
    "Find where a keyword occurs in a file's extracted text and return the matching fragments "
    "with their character offsets. Use it to jump straight to the relevant part of a long "
    "document instead of paging through it."
)
LIST_ATTACHMENTS_DESCRIPTION = (
    "List the files you can currently address: files the user sent, files you produced earlier, "
    "and internal tool results. Tool results are internal artifacts, not user attachments; use "
    "direction=inbound when you need the user's attachments. The current user message's "
    "attachment list is authoritative for that message: if it has no attachment, do not substitute "
    "a historical one. When the user explicitly asks for files produced by a scheduled or "
    "background task execution (for example \"send me the last run's result\"), pass scope=task "
    "with that task_id, then call deliver_artifact for the files the user asked to receive. "
    "Task outputs are normally delivered by the task delivery pipeline; deliver_artifact will "
    "not send one again unless force=true."
)
#: 交付的三种工具结果（设计 §3.6 原文）。**模型据此决定怎么跟用户说**，所以必须说清
#: "发出去了 / 换了形态 / 没发出去且可重试"——含糊的措辞会让模型编一个"已发送"。
#: 契约 `DeliveryResponse.outcome` 的降级取值。只比这一个：其余（含缺省）都按"已交付"看
#: ——因为只有降级需要模型换个说法告诉用户。
_DEGRADED_OUTCOME = "DEGRADED"

DELIVERY_RESULT_DELIVERED = "已交付产物 {artifact_id} 到当前会话（{filename}）"
DELIVERY_RESULT_ALREADY = "产物 {artifact_id}（{filename}）已在当前会话交付过，未重复发送"
DELIVERY_RESULT_DEGRADED = "已发送取件链接（当前渠道不支持直发文件）：{url}"
DELIVERY_RESULT_FAILED = "交付失败（{reason}）：产物已保留（id={artifact_id}），可重试"
DELIVERY_RESULT_TOO_SMALL = (
    "文件太小，当前渠道无法接收（id={artifact_id}）：请补充内容或换一个文件后再发"
)
DELIVERY_RESULT_UNCONFIRMED = (
    "发送结果暂时未知（id={artifact_id}）；系统会继续核实，"
    "不要声称未送达或建议用户重发"
)

def _artifact_write_targets(arguments: Mapping[str, Any]) -> frozenset[str]:
    artifact_id = arguments.get("artifact_id")
    if isinstance(artifact_id, str) and artifact_id:
        return frozenset({f"artifact:{artifact_id}"})
    return frozenset({"artifact"})


def _delivery_write_targets(arguments: Mapping[str, Any]) -> frozenset[str]:
    artifact_id = arguments.get("artifact_id")
    if isinstance(artifact_id, str) and artifact_id:
        return frozenset({f"delivery:{artifact_id}"})
    path = arguments.get("path")
    if isinstance(path, str) and path:
        return frozenset({f"delivery:path:{path}"})
    return frozenset({"delivery"})


def _delivery_operation_key(arguments: Mapping[str, Any]) -> str | None:
    artifact_id = arguments.get("artifact_id")
    if isinstance(artifact_id, str) and artifact_id:
        return f"delivery:{artifact_id}"
    path = arguments.get("path")
    if isinstance(path, str) and path:
        return f"delivery:path:{path}"
    return None


def _workspace_save_write_targets(arguments: Mapping[str, Any]) -> frozenset[str]:
    """`save_attachment_to_workspace` 的写目标：同一个目标路径的并发写不得并行。

    与 `_delivery_write_targets` 同口径——按**路径**声明冲突键；缺路径时退化成工具名的
    命名空间，绝不返回全局通配。
    """
    path = arguments.get("path")
    if isinstance(path, str) and path:
        return frozenset({f"workspace:path:{path}"})
    return frozenset({"workspace"})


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
SAVE_ATTACHMENT_TO_WORKSPACE_DESCRIPTION = (
    "Save the raw bytes of a chat attachment (or a file an earlier step produced) into the "
    "current workspace as a local file, addressed by its attachment id. Use this to hand a file "
    "the user uploaded to a skill that reads it from disk (for example `--file`). Give a "
    "workspace-relative destination path; the tool writes the exact bytes (binary safe) and "
    "returns the path, byte count and checksum. It never modifies the attachment."
)
#: `save_attachment_to_workspace` 的单文件上限。**工具自身上限**，与读取上限（50 MiB）解耦：
#: 落盘是给后续技能上传用的中间件，8 MiB 足够覆盖应急材料，又避免被超大附件拖垮一次运行。
MAX_SAVE_BYTES = 8 * 1024 * 1024
#: 单次搜索返回的命中条数上限（与 `limit` 的字符语义无关，故另设常量）
DEFAULT_SEARCH_HITS = 5
MAX_SEARCH_HITS = 20
#: 命中片段两侧各取的上下文字符数——够模型判断相关性，又不至于把整篇搬回来
SEARCH_CONTEXT_CHARS = 80

logger = get_logger(__name__)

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
#: 呈现给模型的中文标签。**只在这里定义一次**，测试按同一份常量取值。
DIRECTION_LABELS = {
    DIRECTION_INBOUND: "入站",
    DIRECTION_OUTBOUND: "自产",
    DIRECTION_INTERNAL: "内部产物",
}
TOOL_RESULT_LABEL = "工具结果"
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 50

WRITE_ARTIFACT_RESULT_PREFIX = "已写出产物（附件 ID "
SAVE_ATTACHMENT_RESULT_PREFIX = "已保存附件到 workspace（附件 ID "

WRITE_ARTIFACT_DESCRIPTION = (
    "Write complete Markdown text as a file and return its attachment id. "
    "For another output type, produce it with an appropriate skill or workspace program and "
    "use deliver_artifact with its artifact_id or workspace-relative path."
)

def _require_int(arguments: Mapping[str, Any], name: str, default: int, code: str) -> int:
    value = arguments.get(name, default)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise AttachmentToolError(code, f"{name} 必须是整数：{value!r}")


def list_window(arguments: Mapping[str, Any]) -> tuple[int, int]:
    """把枚举入参归一成 `(offset, limit)`；越界**一律拒绝**（不夹紧）。

    与 `read_attachment` 的 `limit` 同口径——同一个概念两套行为，模型学不会。
    """
    offset = _require_int(arguments, "offset", DEFAULT_OFFSET, ATTACHMENT_OFFSET_INVALID)
    limit = _require_int(arguments, "limit", DEFAULT_LIST_LIMIT, ATTACHMENT_LIMIT_INVALID)
    if offset < 0:
        raise AttachmentToolError(ATTACHMENT_OFFSET_INVALID, f"offset 不能为负：{offset}")
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise AttachmentToolError(ATTACHMENT_LIMIT_INVALID, f"limit 必须在 1..{MAX_LIST_LIMIT} 之间：{limit}")
    return offset, limit


def _task_id_argument(value: object) -> uuid.UUID:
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


_PROTECTED_WORKSPACE_ENTRIES = frozenset((*WORKSPACE_DRAFT_ENTRIES, ".draft-activity"))


def _reject_protected_workspace_entry(relative: PurePath) -> None:
    if relative.parts and relative.parts[0] in _PROTECTED_WORKSPACE_ENTRIES:
        raise AttachmentToolError(
            ATTACHMENT_PATH_INVALID,
            "draft workspace entries are not accessible through workspace tools",
        )


def resolve_workspace_path(workspace_dir: Path, value: object) -> Path:
    """校验 workspace 相对路径并返回常规文件路径（不计算 checksum）。"""
    if not isinstance(value, str) or not value.strip():
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must be a non-empty string")
    raw = value.strip()
    relative = PurePosixPath(raw)
    if relative.is_absolute() or ".." in relative.parts or "\\" in raw or "\x00" in raw:
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must be workspace-relative")
    _reject_protected_workspace_entry(relative)
    root = workspace_dir.resolve()
    target = (root / relative).resolve()
    if target == root or root not in target.parents:
        raise AttachmentToolError(
            ATTACHMENT_PATH_INVALID, "path escapes the current agent workspace"
        )
    _reject_protected_workspace_entry(target.relative_to(root))
    if not target.is_file():
        raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "文件不存在或路径不可访问")
    return target


def resolve_workspace_file(workspace_dir: Path, value: object) -> OutputFile:
    """校验 workspace 相对路径并返回可登记的产物事实。

    只接受当前 agent 目录内的常规文件：绝对路径、``..``、反斜杠、NUL、symlink 逃逸
    与超大文件都被拒绝。
    """
    target = resolve_workspace_path(workspace_dir, value)
    size = target.stat().st_size
    if size > MAX_OUTPUT_BYTES:
        raise AttachmentToolError(
            ATTACHMENT_TOO_LARGE, f"文件超过可交付上限（{MAX_OUTPUT_BYTES} 字节）"
        )
    # Canonical workspace-relative identity comes from the resolved file, not
    # the caller's raw alias (internal symlinks or dot segments).
    canonical = target.relative_to(workspace_dir.resolve()).as_posix()
    return OutputFile(
        relative_path=canonical,
        size=size,
        checksum=checksum_file(target),
        path=target,
        workspace_root=workspace_dir.resolve(),
    )


def resolve_workspace_write_target(workspace_dir: Path, value: object) -> Path:
    """校验 workspace 相对路径并返回**待写入**的目标路径（允许文件尚不存在）。

    与 `resolve_workspace_path` 同一套路径安全语义：拒绝绝对路径、`..`、反斜杠与 NUL，
    并解引用后确认目标仍落在 workspace 根内（挡 symlink 逃逸）。唯一差别是不要求目标已存在
    ——写入方会先建父目录、再落字节。越界一律报错，**绝不静默夹紧到根内**。
    """
    if not isinstance(value, str) or not value.strip():
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must be a non-empty string")
    raw = value.strip()
    relative = PurePosixPath(raw)
    if relative.is_absolute() or ".." in relative.parts or "\\" in raw or "\x00" in raw:
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must be workspace-relative")
    root = workspace_dir.resolve()
    target = (root / relative).resolve()
    if target == root or root not in target.parents:
        raise AttachmentToolError(
            ATTACHMENT_PATH_INVALID, "path escapes the current agent workspace"
        )
    return target


def _write_workspace_bytes(target: Path, data: bytes) -> None:
    """原子性无关的简单落盘：建父目录后整块写字节（`target` 已由路径校验保证在 workspace 内）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


class AttachmentToolSet:
    def __init__(
        self,
        *,
        session_factory: SessionFactoryProvider,
        artifact_root: str,
        tenant_id: str,
        run_id: uuid.UUID | None = None,
        conversation_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | None = None,
        has_delivery_route: bool = False,
        delivery_route: DeliveryRouteInput | None = None,
        delivery_client: GatewayDeliveryClient | None = None,
        workspace_dir: Path | None = None,
        output_registrar: SkillOutputArtifactRegistrar | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._artifact_root = artifact_root
        self._tenant_id = tenant_id
        self._run_id = run_id
        self._conversation_id = conversation_id
        #: 本 Run 的归属用户：按 id 取附件时用它判定"这一行是不是我的"（见 `_owned_by_actor`）。
        self._user_id = user_id
        self._agent_id = agent_id
        self._has_delivery_route = has_delivery_route
        #: 会话的交付路由（来自 Run 上下文）。**只有交付动作依赖它**——写不需要。
        self._delivery_route = delivery_route
        self._delivery_client = delivery_client
        #: `deliver_artifact(path=...)`：当前 user + agent 的 workspace 与产物登记器。
        self._workspace_dir = workspace_dir
        self._output_registrar = output_registrar
        self._extractor = AttachmentExtractor(observer=record_document_parse)
        self._read_tools = AttachmentReadTools(
            self._resolve_attachment, extractor=self._extractor
        )

    async def _resolve_attachment(
        self,
        artifact_id: str,
        offset: int,
        limit: int,
        cursor: TextCursor | None,
    ) -> ResolvedAttachment:
        row = await self._load(artifact_id)
        metadata = row.metadata_json or {}
        name = metadata.get("filename")
        key = row.storage_key
        return await resolve_file_attachment(
            artifact_id=str(row.id), media_type=row.media_type,
            filename=name if isinstance(name, str) else "", kind=metadata.get("kind"), size=row.size,
            resolve_path=lambda: self._attachment_path(key), offset=offset, limit=limit, cursor=cursor,
        )

    def register(self, registry: ToolRegistry) -> None:
        string_schema: Mapping[str, Any] = {"type": "string"}
        integer_schema: Mapping[str, Any] = {"type": "integer"}
        self._read_tools.register_read(registry)
        if self._workspace_dir is not None:
            registry.register(
                ToolDefinition(
                    name=READ_WORKSPACE_FILE_TOOL,
                    description=READ_WORKSPACE_FILE_DESCRIPTION,
                    input_schema={
                        "type": "object",
                        "properties": {
                            "path": string_schema,
                            "offset": {**integer_schema, "minimum": 0},
                            "cursor": {"type": "string"},
                            "limit": {**integer_schema, "minimum": 1, "maximum": MAX_TEXT_CHARS},
                        },
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                    effect=ToolEffect.READ,
                    handler=self.read_workspace_file,
                    capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
                    # Same as read_attachment: this content is the answer the model must read.
                    externalizable_result=False,
                )
            )
        registry.register(
            ToolDefinition(
                name=SEARCH_ATTACHMENT_TOOL,
                description=SEARCH_ATTACHMENT_DESCRIPTION,
                input_schema={
                    "type": "object",
                    "properties": {
                        "artifact_id": string_schema,
                        "query": string_schema,
                        "limit": {**integer_schema, "minimum": 1, "maximum": MAX_SEARCH_HITS},
                    },
                    "required": ["artifact_id", "query"],
                    "additionalProperties": False,
                },
                effect=ToolEffect.READ,
                handler=self.search_attachment,
                capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
                # 同 `read_attachment`：命中片段同样是"要给模型读的正文"。被外置的后果更隐蔽——
                # 模型会以为自己搜到了、只是内容"很短"。
                externalizable_result=False,
            )
        )
        registry.register(
            ToolDefinition(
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
                        "limit": {**integer_schema, "minimum": 1, "maximum": MAX_LIST_LIMIT},
                        "offset": {**integer_schema, "minimum": 0},
                    },
                    "additionalProperties": False,
                },
                effect=ToolEffect.READ,
                handler=self.list_attachments,
                capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
            )
        )
        registry.register(
            ToolDefinition(
                name=APPEND_ARTIFACT_TOOL,
                description=APPEND_ARTIFACT_DESCRIPTION,
                input_schema={
                    "type": "object",
                    "properties": {"artifact_id": string_schema, "content": string_schema},
                    "required": ["artifact_id", "content"],
                    "additionalProperties": False,
                },
                effect=ToolEffect.WRITE,
                write_targets=_artifact_write_targets,
                handler=self.append_artifact,
                capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
            )
        )
        registry.register(
            ToolDefinition(
                name=DELIVER_ARTIFACT_TOOL,
                description=DELIVER_ARTIFACT_DESCRIPTION,
                input_schema={
                    "type": "object",
                    "properties": {
                        "artifact_id": string_schema,
                        "path": string_schema,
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
                write_targets=_delivery_write_targets,
                write_operation_key=_delivery_operation_key,
                handler=self.deliver_artifact,
                capabilities=frozenset({ToolCapability.ATTACHMENT_DELIVER}),
            )
        )
        if self._workspace_dir is not None:
            registry.register(
                ToolDefinition(
                    name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL,
                    description=SAVE_ATTACHMENT_TO_WORKSPACE_DESCRIPTION,
                    input_schema={
                        "type": "object",
                        "properties": {"artifact_id": string_schema, "path": string_schema},
                        "required": ["artifact_id", "path"],
                        "additionalProperties": False,
                    },
                    effect=ToolEffect.WRITE,
                    write_targets=_workspace_save_write_targets,
                    handler=self.save_attachment_to_workspace,
                    capabilities=frozenset({ToolCapability.WORKSPACE}),
                )
            )
        self._read_tools.register_view(registry)
        registry.register(
            ToolDefinition(
                name=WRITE_ARTIFACT_TOOL,
                description=WRITE_ARTIFACT_DESCRIPTION,
                input_schema={
                    "type": "object",
                    "properties": {"content": string_schema, "filename": string_schema},
                    "required": ["content"],
                    "additionalProperties": False,
                },
                effect=ToolEffect.WRITE,
                write_targets=static_write_targets("artifact"),
                handler=self.write_artifact,
                capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
            )
        )

    async def read_attachment(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        return await self._read_tools.read_attachment(arguments, call=call)

    async def read_workspace_file(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """Trusted read-only inspection of a workspace file (no shell, no side effects)."""
        if self._workspace_dir is None:
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, "当前运行没有可读取的 workspace"
            )
        path = await asyncio.to_thread(
            resolve_workspace_path, self._workspace_dir, arguments.get("path")
        )
        size = await asyncio.to_thread(path.stat)
        if size.st_size > MAX_READ_BYTES:
            raise AttachmentToolError(
                ATTACHMENT_TOO_LARGE,
                f"workspace 文件超过可读取上限（{MAX_READ_BYTES} 字节）",
            )
        offset = _require_int(arguments, "offset", DEFAULT_OFFSET, ATTACHMENT_OFFSET_INVALID)
        limit = _require_int(arguments, "limit", MAX_TEXT_CHARS, ATTACHMENT_LIMIT_INVALID)
        cursor = _cursor_arg(arguments)
        if cursor is not None and offset:
            raise AttachmentToolError(
                "COMMON_VALIDATION_ERROR", "offset and cursor cannot be used together"
            )
        try:
            validate_text_window(offset, limit)
        except AttachmentToolError as exc:
            raise AttachmentToolError(exc.code, f"{path.name}：{exc.message}") from exc
        data, total, next_cursor = await asyncio.to_thread(
            read_text_segment, path, offset, limit, cursor
        )
        segment = data.decode("utf-8", errors="replace")
        start = cursor.chars if cursor is not None else offset
        note = f"[workspace:{path.name}] 字符 {start}..{start + len(segment)}"
        if total is not None:
            note += f" / 共 {total} 字符"
        if next_cursor is not None:
            note += f"；继续读请用 cursor={encode_cursor(next_cursor)}"
        return ToolResult("\n".join([note, segment]) if segment else note)

    async def search_attachment(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """在已抽取文本里定位关键词，返回命中片段与字符偏移。

        **未命中必须明说**（RULE-01 的同一条精神）：返回空内容会被模型当成"读到了空文档"，
        于是凭空发挥——不命中就直说没命中。
        """
        row = await self._load(arguments.get("artifact_id"))
        query = arguments.get("query")
        if not isinstance(query, str) or not query:
            raise AttachmentToolError(ATTACHMENT_QUERY_INVALID, "query 必填且为非空字符串")
        limit = _require_int(arguments, "limit", DEFAULT_SEARCH_HITS, ATTACHMENT_LIMIT_INVALID)
        if limit < 1 or limit > MAX_SEARCH_HITS:
            raise AttachmentToolError(
                ATTACHMENT_LIMIT_INVALID, f"limit 必须在 1..{MAX_SEARCH_HITS} 之间：{limit}"
            )
        text = await self._extract(row)
        hits: list[int] = []
        cursor = 0
        while len(hits) < limit:
            found = text.find(query, cursor)
            if found < 0:
                break
            hits.append(found)
            cursor = found + len(query)  # 不重叠地前进，避免同一处被反复命中
        name = _filename(row)
        if not hits:
            return ToolResult(f"[{name}] 未命中「{query}」 / 共 {len(text)} 字符")
        lines = [f"[{name}] 命中 {len(hits)} 处 / 共 {len(text)} 字符"]
        for hit in hits:
            start = max(0, hit - SEARCH_CONTEXT_CHARS)
            end = min(len(text), hit + len(query) + SEARCH_CONTEXT_CHARS)
            lines.append(f"offset={hit}：…{text[start:end].replace(chr(10), ' ')}…")
        return ToolResult("\n".join(lines))

    async def list_attachments(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """列出当前可寻址的附件（入站 + 自产）。**空集不是错误**——报错会让模型以为工具坏了。

        租户与归属过滤从 Run 上下文取，**不进工具 schema**：归属一旦成为模型可填的参数，
        越权就只剩一层校验（NFR-SEC-01）。单条 SQL 完成，走既有 `ix_artifact_run` /
        `ix_artifact_conversation`，不做"先查全量再内存过滤"（NFR-PERF-02）。
        """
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
        offset, limit = list_window(arguments)

        stmt = (
            sa.select(Artifact)
            .where(Artifact.tenant_id == self._tenant_id, Artifact.is_deleted.is_(False))
            .order_by(Artifact.create_time.desc())
            .limit(limit)
            .offset(offset)
        )
        if scope == SCOPE_RUN:
            stmt = stmt.where(Artifact.run_id == self._run_id)
        elif scope == SCOPE_AGENT:
            if self._agent_id is None or self._user_id is None:
                raise AttachmentToolError(
                    ATTACHMENT_SCOPE_INVALID, "agent scope requires a trusted agent/user context"
                )
            stmt = stmt.where(
                Artifact.agent_id == self._agent_id,
                Artifact.user_id == self._user_id,
                sa.or_(
                    Artifact.task_id.is_(None),
                    task_owner_predicate(
                        tenant_id=self._tenant_id,
                        user_id=self._user_id,
                        agent_id=self._agent_id,
                    ),
                ),
            )
        elif scope == SCOPE_TASK:
            if self._agent_id is None or self._user_id is None:
                raise AttachmentToolError(
                    ATTACHMENT_SCOPE_INVALID, "task scope requires a trusted agent/user context"
                )
            execution_id = _task_id_argument(task_id)
            stmt = stmt.where(
                task_scope_predicate(
                    tenant_id=self._tenant_id,
                    task_id=execution_id,
                ),
                task_owner_predicate(
                    tenant_id=self._tenant_id,
                    user_id=self._user_id,
                    agent_id=self._agent_id,
                ),
            )
        else:
            stmt = stmt.where(Artifact.conversation_id == self._conversation_id)
        if direction == DIRECTION_INBOUND:
            stmt = stmt.where(Artifact.artifact_type.in_(INBOUND_ARTIFACT_TYPES))
        elif direction == DIRECTION_OUTBOUND:
            stmt = stmt.where(Artifact.artifact_type == AGENT_OUTPUT_ARTIFACT_TYPE)
        elif direction == DIRECTION_INTERNAL:
            stmt = stmt.where(
                Artifact.artifact_type.notin_(
                    (*INBOUND_ARTIFACT_TYPES, AGENT_OUTPUT_ARTIFACT_TYPE)
                )
            )
        # 版本即行：枚举只展示每个逻辑文件的最新版本，不把历史版本当独立附件。
        latest = (
            sa.select(
                Artifact.id.label("id"),
                sa.func.row_number()
                .over(
                    partition_by=Artifact.logical_file_id,
                    order_by=Artifact.version.desc(),
                )
                .label("rn"),
            )
            .where(Artifact.tenant_id == self._tenant_id, Artifact.is_deleted.is_(False))
            .subquery()
        )
        stmt = stmt.where(Artifact.id.in_(sa.select(latest.c.id).where(latest.c.rn == 1)))

        async with self._session_factory()() as session:
            rows = list((await session.execute(stmt)).scalars())

        header = f"[附件 {len(rows)} 条] scope={scope} offset={offset} limit={limit}"
        if not rows:
            return ToolResult(f"{header} —— 当前范围内没有可寻址的附件")
        return ToolResult("\n".join([header, *(_list_line(row) for row in rows)]))

    async def _extract(self, row: Artifact) -> str:
        filename = _filename(row)
        key = row.storage_key

        async def load() -> bytes:
            return await load_attachment_bytes(lambda: self._attachment_path(key), row.size)

        try:
            return await self._extractor.extract(str(row.id), load, row.media_type)
        except AttachmentToolError as exc:
            raise AttachmentToolError(exc.code, f"{filename}：{exc.message}") from exc

    async def view_image(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        return await self._read_tools.view_image(arguments, call=call)

    async def write_artifact(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """把结果写成产物并返回标识。**只写，不管能不能交付**（TASK-005）。

        原先这里还拒绝"没有交付路由"的运行——那把「写」与「可交付」**耦合错了方向**：
        后台任务、控制台触发的 Run 连"写"都做不了，而"写"本身只需要 Run 上下文。
        唯一还需要 Run 上下文的理由是产物行要挂 `run_id`。
        """
        if self._run_id is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前运行不支持写出产物")
        content = arguments.get("content")
        if not isinstance(content, str) or not content:
            raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, "content 必填且为非空字符串")
        raw_name = arguments.get("filename")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "产出.md"

        data = content.encode("utf-8")
        if len(data) > MAX_READ_BYTES:
            raise AttachmentToolError(ATTACHMENT_TOO_LARGE, f"产物超过上限（{MAX_READ_BYTES} 字节）")

        writer = OutputArtifactWriter(
            artifact_root=self._artifact_root,
            session_factory=self._session_factory,
            scope=OutputScope(
                self._tenant_id,
                self._run_id,
                self._conversation_id,
                agent_id=self._agent_id,
                user_id=self._user_id,
            ),
        )
        try:
            row = await writer.save(data, filename=name, media_type="text/markdown", kind="DOCUMENT")
        except OutputArtifactError as exc:
            raise AttachmentToolError(exc.code, exc.message) from exc
        artifact_id = row.id
        # 明确告诉模型"写"与"交"是两件事，否则它会以为写完就等于用户收到了
        return ToolResult(
            f"{WRITE_ARTIFACT_RESULT_PREFIX}{artifact_id}）：{name}。"
            f"如果需要把它交给用户，请再调用 {DELIVER_ARTIFACT_TOOL}"
        )

    async def append_artifact(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """分段追加写长文档：每个版本是新的不可变行，旧版本字节不变。

        追加合并的是**当前版本**的全文；新版本有新 `artifact_id`、`storage_key`、checksum，
        共享 `logical_file_id`。交付要用返回的新 id，旧 id 仍然指向旧内容。
        """
        if self._run_id is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前运行不支持写出产物")
        content = arguments.get("content")
        if not isinstance(content, str) or not content:
            raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, "content 必填且为非空字符串")
        raw_id = arguments.get("artifact_id")
        try:
            artifact_id = uuid.UUID(str(raw_id))
        except (ValueError, TypeError):
            raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "附件不存在或不可访问") from None
        data = content.encode("utf-8")
        writer = OutputArtifactWriter(
            artifact_root=self._artifact_root,
            session_factory=self._session_factory,
            scope=OutputScope(
                self._tenant_id,
                self._run_id,
                self._conversation_id,
                agent_id=self._agent_id,
                user_id=self._user_id,
            ),
        )
        try:
            new_row = await writer.append_artifact(
                artifact_id, data, max_bytes=MAX_READ_BYTES
            )
        except OutputArtifactError as exc:
            raise AttachmentToolError(exc.code, exc.message) from exc
        self._extractor.invalidate(artifact_id)
        self._extractor.invalidate(new_row.id)
        return ToolResult(
            f"已追加到产物（附件 ID {new_row.id}）：{_filename(new_row)}，"
            f"当前 {new_row.size} 字符"
        )

    async def deliver_artifact(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """把产物交给用户 —— **硬需求的落点**。

        **写出成功不等于用户收到**（RULE-03），所以这里只认同步调用回来的**真实结论**，
        并把它如实转成三种工具结果之一：已交付 / 降级为取件链接 / 失败可重试。
        超时按**失败**处理：超时只说明没拿到结论，不说明没发出去。

        schema 里**没有 `note`**：设计把它列进了请求字段，但没定义它在媒体路径上怎么被消费，
        而企微的图片/文件消息**没有文本槽**。给模型一个按了没反应的旋钮，比不给更糟
        （它会以为那句话附上去了）。要支持"文件 + 一句话"，应当由适配器发一条跟随文本，
        那是独立的一次改动。
        """
        if self._delivery_route is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前会话没有可交付的通道，产物发不出去")
        artifact_id = arguments.get("artifact_id")
        path = arguments.get("path")
        if (artifact_id is None) == (path is None):
            raise AttachmentToolError(
                ATTACHMENT_PATH_INVALID, "exactly one of artifact_id or path is required"
            )
        row = (
            await self._register_workspace_path(path)
            if path is not None
            else await self._load(artifact_id)
        )
        allow_internal = arguments.get("allow_internal") is True
        force = arguments.get("force") is True
        if not force and await self._already_delivered(row):
            return self._already_delivered_tool_result(row, call.call_id)
        receipt = await self.deliver_registered(row, allow_internal=allow_internal)
        return self._delivery_tool_result(receipt, row=row, call_id=call.call_id)

    async def save_attachment_to_workspace(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """把附件字节原样落成本地 workspace 文件，供技能以 `--file` 上传。

        **对 artifact 只读**：这里只读附件、不改它；副作用仅限在 workspace 内新写出一个文件。
        路径越界（`..` / 绝对路径 / symlink 逃逸）一律报错，绝不落盘；二进制内容原样写出。
        """
        if self._workspace_dir is None:
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, "当前运行没有可写入的 workspace"
            )
        row = await self._load(arguments.get("artifact_id"))
        # 先校验目标路径再读字节：越界时连读都不必读，更不会留下半截文件。
        target = await asyncio.to_thread(
            resolve_workspace_write_target, self._workspace_dir, arguments.get("path")
        )
        if row.size > MAX_SAVE_BYTES:
            raise AttachmentToolError(
                ATTACHMENT_TOO_LARGE,
                f"{_filename(row)}：附件超过可保存上限（{MAX_SAVE_BYTES} 字节）",
            )
        # 复用既有制品读取（NFS 存储 + 50 MiB 读上限），不重造一套字节通路。
        data = await load_attachment_bytes(lambda: self._attachment_path(row.storage_key), row.size)
        if len(data) > MAX_SAVE_BYTES:
            raise AttachmentToolError(
                ATTACHMENT_TOO_LARGE,
                f"{_filename(row)}：附件超过可保存上限（{MAX_SAVE_BYTES} 字节）",
            )
        try:
            await asyncio.to_thread(_write_workspace_bytes, target, data)
        except OSError as exc:
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, f"无法写入 workspace 文件：{exc}"
            ) from exc
        # 校验按**落盘后的真实字节**计算，而不是内存里的 `data`：写坏了能被发现。
        canonical = target.relative_to(self._workspace_dir.resolve()).as_posix()
        checksum = await asyncio.to_thread(checksum_file, target)
        return ToolResult(
            f"{SAVE_ATTACHMENT_RESULT_PREFIX}{row.id}）：{_filename(row)} -> "
            f"workspace:{canonical}（{len(data)} 字节，{checksum}）"
        )

    async def _already_delivered(self, row: Artifact) -> bool:
        """Task 产物已由任务投递链或前一轮显式交付过：默认不再重复发送。"""
        if getattr(row, "task_id", None) is None:
            return False
        async with self._session_factory()() as session:
            if self._conversation_id is not None:
                published = await session.scalar(
                    sa.select(CanonicalEvent.id)
                    .where(
                        CanonicalEvent.tenant_id == self._tenant_id,
                        CanonicalEvent.conversation_id == self._conversation_id,
                        CanonicalEvent.artifact_id == row.id,
                        CanonicalEvent.event_type == "ARTIFACT_CREATED",
                        CanonicalEvent.is_deleted.is_(False),
                    )
                    .limit(1)
                )
                if published is not None:
                    return True
            if self._delivery_route is not None:
                needle = sa.cast({"attachments": [{"artifact_id": str(row.id)}]}, JSONB)
                delivered = await session.scalar(
                    sa.select(MessageDelivery.id)
                    .where(
                        MessageDelivery.tenant_id == self._tenant_id,
                        MessageDelivery.target_key
                        == delivery_target_key(self._delivery_route),
                        MessageDelivery.status.in_(
                            ("PENDING", "DELIVERING", "UNKNOWN", "DELIVERED", "DEGRADED")
                        ),
                        MessageDelivery.is_deleted.is_(False),
                        MessageDelivery.payload_json.op("@>")(needle),
                    )
                    .limit(1)
                )
                if delivered is not None:
                    return True
        return False

    async def deliver_registered_by_id(
        self,
        artifact_id: str,
        *,
        allow_internal: bool = False,
    ) -> DeliveryReceipt:
        """Public adapter entry for tools that already hold an artifact id."""
        return await self.deliver_registered(
            await self._load(artifact_id),
            allow_internal=allow_internal,
        )

    async def deliver_registered(
        self, row: Artifact, *, allow_internal: bool = False
    ) -> DeliveryReceipt:
        """Deliver one already-registered artifact and return its real outcome."""
        if self._delivery_route is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前会话没有可交付的通道，产物发不出去")
        refusal = self._delivery_refusal(row, allow_internal=allow_internal)
        if refusal is not None:
            raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, refusal)
        # 交付方式按**入口能力**显式选择：外部推送通道走网关投递，站内入口发布到目标会话
        # 的持久流；不在任一能力组的通道显式拒绝，不把"未知"猜成"站内"。
        channel = self._delivery_route.channel
        # 站内入口集合含外部 JWT 平台通道（按平台配置动态合成）：新增平台无需改这里，
        # 否则外部平台会话里产出的文件会落不进会话流而报「无处可写」。
        if is_local_stream_channel(
            channel, web_surface_channels_from_settings(process_settings())
        ):
            return await self._publish_to_conversation(row, allow_internal=allow_internal)
        if channel in OUTBOUND_CHANNELS:
            return await self._deliver_via_gateway(row)
        raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前通道不支持交付产物")

    @staticmethod
    def _delivery_fact(
        row: Artifact, *, call_id: str, confirmed: bool, outcome: str
    ) -> DeliveryFact:
        return DeliveryFact(
            tool_call_id=call_id,
            artifact_id=str(row.id),
            version=str(row.version),
            checksum=str(row.checksum or ""),
            confirmed=confirmed,
            outcome=outcome,
        )

    def _already_delivered_tool_result(self, row: Artifact, call_id: str) -> ToolResult:
        outcome = replace(
            not_applicable_outcome(),
            delivery_fact=self._delivery_fact(
                row, call_id=call_id, confirmed=True, outcome="ALREADY_DELIVERED"
            ),
        )
        return ToolResult(
            DELIVERY_RESULT_ALREADY.format(artifact_id=row.id, filename=_filename(row)),
            outcome=outcome,
        )

    @staticmethod
    def _delivery_tool_result(
        receipt: DeliveryReceipt, *, row: Artifact, call_id: str
    ) -> ToolResult:
        fact = AttachmentToolSet._delivery_fact(
            row,
            call_id=call_id,
            confirmed=receipt.outcome is DeliveryOutcome.DELIVERED,
            outcome=receipt.outcome.value,
        )
        base = (
            unconfirmed_delivery_outcome()
            if receipt.outcome is DeliveryOutcome.UNCONFIRMED
            else not_applicable_outcome()
        )
        return ToolResult(receipt.text, outcome=replace(base, delivery_fact=fact))

    async def _publish_to_conversation(
        self, row: Artifact, *, allow_internal: bool = False
    ) -> DeliveryReceipt:
        """站内入口的交付：目标会话里的持久发布事实（站内入口的"收到"就是这条事实）。"""
        if self._run_id is None or self._conversation_id is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前运行没有可交付的会话")
        try:
            await publish_artifact_to_conversation(
                self._session_factory,
                tenant_id=self._tenant_id,
                conversation_id=self._conversation_id,
                run_id=self._run_id,
                artifact_id=row.id,
                allow_internal=allow_internal,
            )
        except PublicationError as exc:
            raise AttachmentToolError(exc.code, exc.message) from exc
        except Exception as exc:  # noqa: BLE001 - 存储/数据库抖动：如实回"可重试"，绝不谎报已交付
            logger.warning(
                "artifact_publication_failed artifact_id=%s error=%s",
                row.id,
                type(exc).__name__,
            )
            return DeliveryReceipt(
                outcome=DeliveryOutcome.FAILED,
                artifact_id=str(row.id),
                text=DELIVERY_RESULT_FAILED.format(
                    reason=ATTACHMENT_WRITE_UNAVAILABLE, artifact_id=row.id
                ),
            )
        return DeliveryReceipt(
            outcome=DeliveryOutcome.DELIVERED,
            artifact_id=str(row.id),
            text=DELIVERY_RESULT_DELIVERED.format(
                artifact_id=row.id, filename=_filename(row)
            ),
        )

    async def _deliver_via_gateway(self, row: Artifact) -> DeliveryReceipt:
        """登记显式文件后立即尝试；与后台泵争同一租约，未获租只等已有结果。"""
        if (
            self._delivery_client is None
            or self._delivery_route is None
            or self._run_id is None
        ):
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, "当前会话没有可交付的通道，产物发不出去"
            )
        source = (row.metadata_json or {}).get("source")
        single_type: Literal["image", "artifact"] = (
            "image" if artifact_kind(row) == "IMAGE" else "artifact"
        )
        file_only = isinstance(source, str) and source in ExportArtifactSource
        payload = MessageDeliveryPayload(
            attachments=(attachment_ref(row),),
            single_type=single_type,
            file_only=file_only,
        )
        key = run_artifact_key(self._run_id, row.id)
        try:
            async with self._session_factory()() as session, session.begin():
                receipt = await enqueue_message_delivery(
                    session,
                    tenant_id=self._tenant_id,
                    owner_type="RUN",
                    owner_id=self._run_id,
                    message_key=key,
                    kind="ARTIFACT",
                    route=self._delivery_route,
                    payload=payload,
                    agent_id=self._agent_id,
                    platform_user_id=self._user_id,
                )
        except Exception as exc:  # noqa: BLE001 - 登记失败如实回可重试，不谎报已送达
            logger.warning(
                "explicit_delivery_register_failed artifact_id=%s error=%s",
                row.id,
                type(exc).__name__,
            )
            return DeliveryReceipt(
                outcome=DeliveryOutcome.FAILED,
                artifact_id=str(row.id),
                text=DELIVERY_RESULT_FAILED.format(
                    reason=ATTACHMENT_WRITE_UNAVAILABLE, artifact_id=row.id
                ),
            )
        service = MessageDeliveryService(
            self._session_factory, delivery_policy_from_settings(None)
        )
        intent = MessageDeliveryIntent(
            delivery_id=receipt.id,
            tenant_id=self._tenant_id,
            message_key=key,
            target_key=receipt.target_key,
            kind="ARTIFACT",
            owner_type="RUN",
            owner_id=self._run_id,
            route=self._delivery_route,
            payload=payload,
            attempt=1,
            message_id=None,
            agent_id=self._agent_id,
            platform_user_id=self._user_id,
        )
        try:
            outcome = await deliver_registered_now(
                sessions=self._session_factory,
                protocol=service,
                sender=GatewayMessageDeliverySender(self._delivery_client),
                intent=intent,
                wait_sec=process_settings().channel_delivery_timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001 - 结果未知不得当成失败重发
            logger.warning(
                "explicit_delivery_unconfirmed artifact_id=%s error=%s",
                row.id,
                type(exc).__name__,
            )
            return DeliveryReceipt(
                outcome=DeliveryOutcome.UNCONFIRMED,
                artifact_id=str(row.id),
                text=DELIVERY_RESULT_UNCONFIRMED.format(artifact_id=row.id),
            )
        if outcome.outcome == "DELIVERED":
            await self._publish_explicit_delivery(row)
            return DeliveryReceipt(
                outcome=DeliveryOutcome.DELIVERED,
                artifact_id=str(row.id),
                text=DELIVERY_RESULT_DELIVERED.format(
                    artifact_id=row.id, filename=_filename(row)
                ),
            )
        if outcome.outcome == "DEGRADED":
            fallback = (outcome.result or {}).get("fallback_url")
            if not isinstance(fallback, str) or not fallback:
                return DeliveryReceipt(
                    outcome=DeliveryOutcome.UNCONFIRMED,
                    artifact_id=str(row.id),
                    text=DELIVERY_RESULT_UNCONFIRMED.format(artifact_id=row.id),
                )
            await self._publish_explicit_delivery(row)
            return DeliveryReceipt(
                outcome=DeliveryOutcome.DEGRADED,
                artifact_id=str(row.id),
                text=DELIVERY_RESULT_DEGRADED.format(url=fallback),
                fallback_url=fallback,
            )
        if outcome.outcome == "FAILED":
            code = (outcome.result or {}).get("code") or "DELIVERY_FAILED"
            text = (
                DELIVERY_RESULT_TOO_SMALL.format(artifact_id=row.id)
                if code == "ARTIFACT_TOO_SMALL"
                else DELIVERY_RESULT_FAILED.format(
                    reason=code, artifact_id=row.id
                )
            )
            return DeliveryReceipt(
                outcome=DeliveryOutcome.FAILED,
                artifact_id=str(row.id),
                text=text,
            )
        return DeliveryReceipt(
            outcome=DeliveryOutcome.UNCONFIRMED,
            artifact_id=str(row.id),
            text=DELIVERY_RESULT_UNCONFIRMED.format(artifact_id=row.id),
        )

    async def _publish_explicit_delivery(self, row: Artifact) -> None:
        """显式交付成功后落一条会话事实：终态消息按附件身份去重，不再重复推同一文件。"""
        if self._run_id is None or self._conversation_id is None:
            return
        try:
            await publish_artifact_to_conversation(
                self._session_factory,
                tenant_id=self._tenant_id,
                conversation_id=self._conversation_id,
                run_id=self._run_id,
                artifact_id=row.id,
            )
        except Exception as exc:  # noqa: BLE001 - 已真实发送；事实写入失败只影响去重，不回滚交付
            logger.warning(
                "explicit_artifact_publication_failed artifact_id=%s error=%s",
                row.id,
                type(exc).__name__,
            )

    def _delivery_refusal(self, row: Artifact, *, allow_internal: bool = False) -> str | None:
        """这一行能不能交付给用户？不能则返回**给模型看的原因**，能则 `None`。

        准入：
        1. 本用户的 `OUTPUT`（含历史 Run/任务产出，归属已由 `_load` 校验）；
        2. 本会话里的入站附件；
        3. `TOOL_RESULT` 仅在用户明确要求（`allow_internal=True`）时允许，归属仍由 `_load` 校验。
        """
        if row.artifact_type == AGENT_OUTPUT_ARTIFACT_TYPE:
            return None
        if row.artifact_type in INBOUND_ARTIFACT_TYPES:
            if self._conversation_id is not None and row.conversation_id == self._conversation_id:
                return None
            return f"{_filename(row)}：只能交付本会话里收到的附件"
        if row.artifact_type == TOOL_RESULT_ARTIFACT_TYPE:
            if allow_internal:
                return None
            return f"{_filename(row)}：工具结果是内部产物；用户明确要求时可带 allow_internal=true 交付"
        return f"{_filename(row)}：这类产物不能交付给用户"

    def _owned_by_actor(self, user_id: uuid.UUID) -> Any:
        """归属谓词：这一行附件属于 `user_id` 吗？

        **用户维度**：`tenant_id` 是租户（一个组织），同租户下有多个用户；`artifact` 没有 user 列，
        归属由它的会话（`conversation.user_id`）或它的 Run（`run_record.user_id`）推出。两个 EXISTS
        走既有 `ix_artifact_conversation` / `ix_artifact_run`，不做"先查全量再内存过滤"（NFR-PERF-02）。
        """
        by_conversation = (
            sa.select(sa.literal(1))
            .where(
                Conversation.id == Artifact.conversation_id,
                Conversation.tenant_id == self._tenant_id,
                Conversation.user_id == user_id,
                Conversation.is_deleted.is_(False),
            )
            .exists()
        )
        by_run = (
            sa.select(sa.literal(1))
            .where(
                RunRecord.id == Artifact.run_id,
                RunRecord.tenant_id == self._tenant_id,
                RunRecord.user_id == user_id,
                RunRecord.is_deleted.is_(False),
            )
            .exists()
        )
        by_task = task_owner_predicate(
            tenant_id=self._tenant_id,
            user_id=user_id,
            agent_id=self._agent_id,
        )
        return sa.or_(by_conversation, by_run, by_task)

    def _scoped_query(self, artifact_id: object) -> sa.Select[tuple[Artifact]]:
        """按 id 取附件行的**唯一**口径：租户 + 未软删 + **归属本人**；标识非法即按"不存在"。

        少任何一条都会造出越权读取：只按 id 取 ⇒ 同租户任一用户拿到一个 UUID 就能读到别人的
        文件（2026-10-06 review）。拿不到本 Run 的用户身份时 **fail closed**（一律不认）。
        """
        try:
            parsed = uuid.UUID(str(artifact_id))
        except (ValueError, TypeError) as exc:
            raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "附件不存在或不可访问") from exc
        owned: Any = sa.false() if self._user_id is None else self._owned_by_actor(self._user_id)
        return sa.select(Artifact).where(
            Artifact.id == parsed,
            Artifact.tenant_id == self._tenant_id,
            Artifact.is_deleted.is_(False),
            owned,
        )

    async def _register_workspace_path(self, value: object) -> Artifact:
        """把 workspace 里已有文件登记成当前 Run 的产物，再交给交付链路。"""
        if self._workspace_dir is None or self._output_registrar is None:
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, "当前运行没有可交付的 workspace"
            )
        try:
            output = await asyncio.to_thread(resolve_workspace_file, self._workspace_dir, value)
            rejection_check = getattr(
                type(self._output_registrar), "rejected_reason", None
            )
            if callable(rejection_check):
                rejected = rejection_check(self._output_registrar, output.relative_path)
                if rejected:
                    logger.warning(
                        "deliver_artifact_rejected_output_path path=%s reason=%s",
                        output.relative_path,
                        rejected,
                    )
                    raise AttachmentToolError(
                        ATTACHMENT_WRITE_UNAVAILABLE,
                        "该文件来自被拒绝或不完整的技能输出，不能登记交付",
                    )
            artifact_id = await self._output_registrar.register(output)
        except OutputArtifactError as exc:
            raise AttachmentToolError(exc.code, exc.message) from exc
        except OSError as exc:
            raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "文件不存在或路径不可访问") from exc
        return await self._load(artifact_id)

    async def _load(self, artifact_id: object) -> Artifact:
        """按标识取附件行。**租户 + 归属**：越权一律按"不存在"处理 —— 不回显对方的存在性、
        文件名或标识本身（`harness-auth#RULE-auth-001`：未授权资源不得进入 ToolRegistry 视野）。"""
        async with self._session_factory()() as session:
            row = (await session.execute(self._scoped_query(artifact_id))).scalar_one_or_none()
        if row is None or row.is_deleted or row.tenant_id != self._tenant_id:
            raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "附件不存在或不可访问")
        return row

    def _attachment_path(self, key: str) -> Path:
        return NfsArtifactStore(self._artifact_root).resolve(key)


def _cursor_arg(arguments: Mapping[str, Any]) -> TextCursor | None:
    raw = arguments.get("cursor")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise AttachmentToolError("COMMON_VALIDATION_ERROR", "cursor must be a non-empty string")
    return decode_cursor(raw)


def _filename(row: Artifact) -> str:
    name = (row.metadata_json or {}).get("filename")
    return name if isinstance(name, str) and name else "(未命名)"


def _list_line(row: Artifact) -> str:
    """枚举里的一行：`id · 文件名 · MIME · 大小 · 方向 · 时间`。

    **id 放最前且不加任何修饰** —— 模型要能原样复制去调 `read_attachment`/`search_attachment`；
    方向用类型判定（出站只有 `AGENT_OUTPUT` 一种），不按"有没有 run_id"——后台任务的自产产物
    `run_id` 为空，那样判会把它误报成入站。
    """
    if row.artifact_type in INBOUND_ARTIFACT_TYPES:
        label = DIRECTION_LABELS[DIRECTION_INBOUND]
    elif row.artifact_type == AGENT_OUTPUT_ARTIFACT_TYPE:
        label = DIRECTION_LABELS[DIRECTION_OUTBOUND]
    elif row.artifact_type == TOOL_RESULT_ARTIFACT_TYPE:
        label = TOOL_RESULT_LABEL
    else:
        label = DIRECTION_LABELS[DIRECTION_INTERNAL]
    created = row.create_time.isoformat() if row.create_time is not None else ""
    return (
        f"- {row.id} · {_filename(row)} · {row.media_type} · {row.size} B"
        f" · {label} · {created or '-'}"
    )
