"""附件读取工具：`read_attachment` 与 `view_image`（设计 API-06 / AD-4-B）。

**类型无关、入口无关**：抽取落在 agent 侧，任何入口落进 artifact 的东西都能读（企微附件、
Console 上传、skill 产出）。渠道层因此不必背内容理解。

**为什么 `view_image` 要追加一条 user 消息**：历史轮次的图片只留文本引用（AD-3-B），模型想
重看得主动取用；而 OpenAI 协议的 **tool 角色不能携带图像块** —— 只能由运行时在工具结果之后
补一条带图像块的 user 消息。这是 `ToolDefinition.follow_up_messages` 存在的唯一理由。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path, PurePath, PurePosixPath
from typing import Any

import sqlalchemy as sa
from muad_agent_core.sandbox import WORKSPACE_DRAFT_ENTRIES
from muad_agent_core.skill import OutputFile, checksum_file
from muad_agent_core.tools import (
    ArtifactRef,
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolRegistry,
    ToolResult,
)
from muad_agent_core.tools.outcome import (
    DeliveryFact,
    not_applicable_outcome,
    unconfirmed_delivery_outcome,
)
from muad_agent_tools.ports import DeliveryOutcome, DeliveryReceipt, ExportArtifactSource
from muad_agent_tools.runtime.attachments import (
    DELIVER_ARTIFACT_TOOL,
    DIRECTION_INBOUND,
    DIRECTION_INTERNAL,
    DIRECTION_OUTBOUND,
    SCOPE_AGENT,
    SCOPE_RUN,
    SCOPE_TASK,
    append_arguments,
    append_artifact_definition,
    artifact_content,
    deliver_artifact_definition,
    delivery_target,
    list_attachments_definition,
    list_filters,
    list_window,
    read_workspace_file_definition,
    search_arguments,
    search_attachment_definition,
    task_id_argument,
    write_artifact_definition,
)
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_PATH_INVALID,
    ATTACHMENT_SCOPE_INVALID,
    ATTACHMENT_TOO_LARGE,
    ATTACHMENT_TYPE_UNSUPPORTED,
    ATTACHMENT_WRITE_UNAVAILABLE,
    MAX_READ_BYTES,
    AttachmentExtractor,
    AttachmentReadTools,
    AttachmentToolError,
    ResolvedAttachment,
    TextCursor,
    encode_cursor,
    load_attachment_bytes,
    read_text_segment,
    read_window,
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
from muad_logging import get_logger
from muad_message_delivery import run_artifact_key

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.gateway_delivery_client import (
    GatewayDeliveryClient,
)
from ...infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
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
    MessageSendOutcome,
    deliver_registered_now,
    wait_for_receipt,
)
from .delivery import (
    PriorDelivery,
    delivery_ordinal,
    stored_task_outcome,
    task_part_outcome,
    with_prior_delivery,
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
from .publication import PublicationError, publish_artifact_to_conversation, source_event_id
from .reference import artifact_kind, attachment_ref
from .task_artifacts import task_owner_predicate, task_scope_predicate
from .tool_results import TOOL_RESULT_ARTIFACT_TYPE

#: 入站产物类型（封闭集合，定义在入站落库模块里）。方向判定按**类型**而不是按 run_id 是否存在——
#: 后台任务的自产产物 `run_id` 为空，用"有没有 run"判方向会把它误判成入站。
INBOUND_ARTIFACT_TYPES = (INBOUND_DOCUMENT, INBOUND_IMAGE, INBOUND_OTHER)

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

#: 命中片段两侧各取的上下文字符数——够模型判断相关性，又不至于把整篇搬回来
SEARCH_CONTEXT_CHARS = 80

logger = get_logger(__name__)

#: 呈现给模型的中文标签。**只在这里定义一次**，测试按同一份常量取值。
DIRECTION_LABELS = {
    DIRECTION_INBOUND: "入站",
    DIRECTION_OUTBOUND: "自产",
    DIRECTION_INTERNAL: "内部产物",
}
TOOL_RESULT_LABEL = "工具结果"
WRITE_ARTIFACT_RESULT_PREFIX = "已写出产物（附件 ID "
#: 把会话附件另存进 workspace 的工具（与 read_workspace_file 对称的写侧）。
SAVE_ATTACHMENT_TO_WORKSPACE_TOOL = "save_attachment_to_workspace"
SAVE_ATTACHMENT_TO_WORKSPACE_DESCRIPTION = (
    "把本次会话里的一个附件另存到当前 agent 的 workspace 路径。"
    "只接受 workspace 相对路径；同内容已存在时直接复用，不重复写。"
)
SAVE_ATTACHMENT_RESULT_PREFIX = "已保存附件到 workspace（附件 ID "
MAX_SAVE_BYTES = 8 * 1024 * 1024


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


def resolve_workspace_write_target(workspace_dir: Path, value: object) -> Path:
    """校验 workspace 相对写入路径并返回目标（允许目标尚不存在）。

    写侧不跟随既有文件解析：返回 `root / relative` 的常规路径，父目录必须是
    workspace 内的真实目录，禁止符号链接把写入带出 workspace。
    """
    if not isinstance(value, str) or not value.strip():
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must be a non-empty string")
    raw = value.strip()
    relative = PurePosixPath(raw)
    if relative.is_absolute() or ".." in relative.parts or "\\" in raw or "\x00" in raw:
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must be workspace-relative")
    _reject_protected_workspace_entry(relative)
    root = workspace_dir.resolve()
    if not relative.parts:
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path must name a file")
    parent = root
    for part in relative.parts[:-1]:
        parent = parent / part
        if parent.exists() and parent.is_symlink():
            raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path escapes the current agent workspace")
    resolved_parent = parent.resolve() if parent.exists() else parent
    if root not in resolved_parent.parents and resolved_parent != root:
        raise AttachmentToolError(ATTACHMENT_PATH_INVALID, "path escapes the current agent workspace")
    return root / relative


def _write_workspace_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _workspace_save_write_targets(arguments: Mapping[str, Any]) -> frozenset[str]:
    """`save_attachment_to_workspace` 声明的写入目标（workspace 相对路径）。"""
    raw = arguments.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return frozenset()
    try:
        relative = PurePosixPath(raw.strip())
        if relative.is_absolute() or ".." in relative.parts:
            return frozenset()
        return frozenset({relative.as_posix()})
    except ValueError:
        return frozenset()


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
        self._read_tools.register_read(registry)
        if self._workspace_dir is not None:
            registry.register(read_workspace_file_definition(self.read_workspace_file))
            registry.register(
                ToolDefinition(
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
                    handler=self.save_attachment_to_workspace,
                    capabilities=frozenset({ToolCapability.WORKSPACE}),
                )
            )
        registry.register(search_attachment_definition(self.search_attachment))
        registry.register(list_attachments_definition(self.list_attachments))
        registry.register(append_artifact_definition(self.append_artifact))
        registry.register(deliver_artifact_definition(
            self.deliver_artifact, resource=self.delivery_resource, operation_key=self._delivery_key,
        ))
        self._read_tools.register_view(registry)
        registry.register(write_artifact_definition(self.write_artifact))

    async def read_attachment(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        return await self._read_tools.read_attachment(arguments, call=call)

    async def save_attachment_to_workspace(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """把会话附件字节原样落成本地 workspace 文件，供技能以 `--file` 上传。

        **对 artifact 只读**：只读附件、不改它；副作用仅限在 workspace 内新写出一个文件。
        路径越界（`..` / 绝对路径 / symlink 逃逸）一律报错；二进制内容原样写出。
        """
        if self._workspace_dir is None:
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, "当前运行没有可写入的 workspace"
            )
        row = await self._load(arguments.get("artifact_id"))
        # 先校验目标路径再读字节：越界时连读都不读，也不会留下半截文件。
        target = await asyncio.to_thread(
            resolve_workspace_write_target, self._workspace_dir, arguments.get("path")
        )
        if row.size > MAX_SAVE_BYTES:
            raise AttachmentToolError(
                ATTACHMENT_TOO_LARGE,
                f"{_filename(row)}：附件超过可保存上限（{MAX_SAVE_BYTES} 字节）",
            )
        # 复用既有制品读取（NFS 存储 + 读上限），不重造一套字节通路。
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
        offset, limit, cursor = read_window(arguments)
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
        query, limit = search_arguments(arguments)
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
        """仅按 Run 的可信归属在一条 SQL 中列出当前可寻址的附件，空集也是成功。"""
        scope, task_id, direction = list_filters(arguments)
        offset, limit = list_window(arguments)

        stmt = (
            sa.select(Artifact)
            .where(Artifact.tenant_id == self._tenant_id, Artifact.is_deleted.is_(False))
            .order_by(Artifact.create_time.desc())
            .limit(limit)
            .offset(offset)
        )
        stmt = self._scope_attachments(stmt, scope, task_id)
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

    def _scope_attachments(
        self, stmt: sa.Select[tuple[Artifact]], scope: str, task_id: object
    ) -> sa.Select[tuple[Artifact]]:
        if scope == SCOPE_RUN:
            return stmt.where(Artifact.run_id == self._run_id)
        if scope not in (SCOPE_AGENT, SCOPE_TASK):
            return stmt.where(Artifact.conversation_id == self._conversation_id)
        if self._agent_id is None or self._user_id is None:
            raise AttachmentToolError(
                ATTACHMENT_SCOPE_INVALID, f"{scope} scope requires a trusted agent/user context"
            )
        owner = task_owner_predicate(
            tenant_id=self._tenant_id, user_id=self._user_id, agent_ids=(self._agent_id,)
        )
        if scope == SCOPE_AGENT:
            return stmt.where(
                Artifact.agent_id == self._agent_id,
                Artifact.user_id == self._user_id,
                sa.or_(Artifact.task_id.is_(None), owner),
            )
        return stmt.where(
            task_scope_predicate(tenant_id=self._tenant_id, task_id=task_id_argument(task_id)),
            owner,
        )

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
        content = artifact_content(arguments)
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
        artifact_id, content = append_arguments(arguments)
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

    @property
    def delivery_resource(self) -> str:
        route = self._delivery_route
        if route is None:
            return "delivery"
        if route.channel in OUTBOUND_CHANNELS:
            return f"delivery:{delivery_target_key(route)}"
        return f"delivery:conversation:{self._conversation_id}"

    def _delivery_key(self, arguments: Mapping[str, object]) -> str | None:
        if (self._run_id is None or self._delivery_route is None
                or self._delivery_route.channel not in OUTBOUND_CHANNELS or "path" in arguments):
            return None
        try:
            artifact_id = uuid.UUID(str(arguments.get("artifact_id")))
        except ValueError:
            return None
        return run_artifact_key(self._run_id, artifact_id)

    async def deliver_artifact(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        if self._delivery_route is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前会话没有可交付的通道，产物发不出去")
        artifact_id, path = delivery_target(arguments)
        if path is not None:
            artifact_id = await self._register_workspace_path(path)
        row, prior = await self._delivery_input(artifact_id)
        receipt = await self.deliver_registered(
            row, prior=prior, allow_internal=arguments.get("allow_internal") is True,
            force=arguments.get("force") is True,
        )
        return self._delivery_tool_result(receipt, row=row, call_id=call.call_id)

    async def deliver_export(self, artifact: ArtifactRef) -> DeliveryReceipt:
        row, prior = await self._delivery_input(artifact.artifact_id)
        if (artifact.version, artifact.checksum) != (row.version, row.checksum):
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "导出产物版本或校验值已变化")
        return await self.deliver_registered(row, prior=prior)

    async def _delivery_input(self, artifact_id: object) -> tuple[Artifact, PriorDelivery | None]:
        route = self._delivery_route
        if route is None or route.channel not in OUTBOUND_CHANNELS or self._run_id is None:
            return await self._load(artifact_id), None
        query = with_prior_delivery(
            self._scoped_query(artifact_id), tenant_id=self._tenant_id, run_id=self._run_id,
            conversation_id=self._conversation_id, route=route,
        )
        async with self._session_factory()() as session:
            item = (await session.execute(query)).one_or_none()
        if item is None:
            raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "附件不存在或不可访问")
        row, message, parent_id, source_run_id, awaiting = item
        if message is None and not awaiting:
            return row, None
        return row, PriorDelivery(message, parent_id, source_run_id)

    async def deliver_registered(
        self, row: Artifact, *, prior: PriorDelivery | None = None,
        allow_internal: bool = False, force: bool = False,
    ) -> DeliveryReceipt:
        route = self._delivery_route
        if route is None:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前会话没有可交付的通道，产物发不出去")
        refusal = self._delivery_refusal(row, allow_internal=allow_internal)
        if refusal is not None:
            raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, refusal)
        if is_local_stream_channel(route.channel, web_surface_channels_from_settings(process_settings())):
            if row.task_id is not None and not force and await self._published(row):
                return self._already_delivered(row)
            return await self._publish_to_conversation(row, allow_internal=allow_internal)
        if route.channel not in OUTBOUND_CHANNELS:
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "当前通道不支持交付产物")
        if prior is not None:
            receipt = await self._prior_receipt(row, prior, route, force=force)
            if receipt is not None:
                return receipt
        return await self._deliver_via_gateway(row)

    async def _prior_receipt(
        self, row: Artifact, prior: PriorDelivery, route: DeliveryRouteInput, *, force: bool,
    ) -> DeliveryReceipt | None:
        message = prior.message
        if message is None:
            return self._unknown_receipt(row)
        ordinal = delivery_ordinal(
            message, prior.verified_parent_id, row, route, self._user_id, self._agent_id,
        )
        if ordinal is None:
            return self._unknown_receipt(row)
        waiting = message.status in {"PENDING", "DELIVERING"}
        if waiting:
            result = await wait_for_receipt(
                self._session_factory, tenant_id=self._tenant_id,
                message_key=message.message_key, target_key=message.target_key,
                wait_sec=process_settings().channel_delivery_timeout_sec,
            )
            if message.owner_type == "RUN":
                return await self._gateway_receipt(row, result)
            result = task_part_outcome(message, ordinal, result)
        elif message.owner_type == "TASK":
            result = stored_task_outcome(message, row, ordinal)
        elif message.status == "DEGRADED":
            result = MessageSendOutcome("DEGRADED", {"fallback_url": message.fallback_url})
        elif message.status == "DELIVERED" and message.delivered_at is not None:
            result = MessageSendOutcome("DELIVERED")
        else:
            return self._unknown_receipt(row)
        if result.outcome != "DELIVERED":
            return await self._gateway_receipt(row, result, replay=True)
        # 同一轮内，任务自动交付已满足原请求，force 不能把一次交付变成两次。
        same_run = self._run_id in (message.owner_id, prior.source_run_id)
        if waiting or same_run or (row.task_id is not None and not force):
            return self._already_delivered(row)
        return None

    async def _published(self, row: Artifact) -> bool:
        if self._conversation_id is None:
            return False
        event = CanonicalEvent
        async with self._session_factory()() as session:
            previous = (await session.execute(
                sa.select(event.run_id, event.source_event_id)
                .where(event.tenant_id == self._tenant_id,
                       event.conversation_id == self._conversation_id,
                       event.artifact_id == row.id, event.event_type == "ARTIFACT_CREATED",
                       event.is_deleted.is_(False)).order_by(event.seq.desc()).limit(1)
            )).one_or_none()
        if previous is None:
            return False
        if previous.source_event_id != source_event_id(
            conversation_id=self._conversation_id, run_id=previous.run_id,
            artifact_id=row.id, checksum=row.checksum,
        ):
            raise AttachmentToolError(ATTACHMENT_WRITE_UNAVAILABLE, "无法核实原发布版本")
        return True

    @staticmethod
    def _already_delivered(row: Artifact) -> DeliveryReceipt:
        return DeliveryReceipt(
            DeliveryOutcome.DELIVERED, str(row.id),
            DELIVERY_RESULT_ALREADY.format(artifact_id=row.id, filename=_filename(row)),
        )

    @staticmethod
    def _unknown_receipt(row: Artifact) -> DeliveryReceipt:
        return DeliveryReceipt(
            DeliveryOutcome.UNCONFIRMED, str(row.id),
            DELIVERY_RESULT_UNCONFIRMED.format(artifact_id=row.id),
        )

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
                artifact_id=row.id, expected=(row.version, row.checksum),
                allow_internal=allow_internal,
            )
        except PublicationError as exc:
            raise AttachmentToolError(exc.code, exc.message) from exc
        except Exception as exc:  # noqa: BLE001 - 即使提交成功，连接中断也可能丢失回执
            logger.warning(
                "artifact_publication_unconfirmed artifact_id=%s error=%s", row.id, type(exc).__name__,
            )
            return self._unknown_receipt(row)
        return DeliveryReceipt(
            outcome=DeliveryOutcome.DELIVERED,
            artifact_id=str(row.id),
            text=DELIVERY_RESULT_DELIVERED.format(
                artifact_id=row.id, filename=_filename(row)
            ),
        )

    async def _register_delivery(
        self, row: Artifact, route: DeliveryRouteInput, run_id: uuid.UUID,
    ) -> MessageDeliveryIntent:
        source = (row.metadata_json or {}).get("source")
        payload = MessageDeliveryPayload(
            attachments=(attachment_ref(row),),
            single_type="image" if artifact_kind(row) == "IMAGE" else "artifact",
            file_only=isinstance(source, str) and source in ExportArtifactSource,
        )
        key = run_artifact_key(run_id, row.id)
        async with self._session_factory()() as session, session.begin():
            receipt = await enqueue_message_delivery(
                session, tenant_id=self._tenant_id, owner_type="RUN", owner_id=run_id,
                message_key=key, kind="ARTIFACT", route=route, payload=payload,
                agent_id=self._agent_id, platform_user_id=self._user_id,
            )
        return MessageDeliveryIntent(
            delivery_id=receipt.id, tenant_id=self._tenant_id, message_key=key,
            target_key=receipt.target_key, kind="ARTIFACT", owner_type="RUN", owner_id=run_id,
            route=route, payload=payload, attempt=1, message_id=None, agent_id=self._agent_id,
            platform_user_id=self._user_id,
        )

    async def _deliver_via_gateway(self, row: Artifact) -> DeliveryReceipt:
        if self._delivery_client is None or self._delivery_route is None or self._run_id is None:
            raise AttachmentToolError(
                ATTACHMENT_WRITE_UNAVAILABLE, "当前会话没有可交付的通道，产物发不出去"
            )
        try:
            intent = await self._register_delivery(row, self._delivery_route, self._run_id)
            outcome = await deliver_registered_now(
                sessions=self._session_factory,
                protocol=MessageDeliveryService(self._session_factory, delivery_policy_from_settings(None)),
                sender=GatewayMessageDeliverySender(self._delivery_client),
                intent=intent, wait_sec=process_settings().channel_delivery_timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001 - 登记的提交回执同样可能丢失
            logger.warning(
                "explicit_delivery_unconfirmed artifact_id=%s error=%s", row.id, type(exc).__name__,
            )
            return self._unknown_receipt(row)
        return await self._gateway_receipt(row, outcome)

    async def _gateway_receipt(
        self, row: Artifact, outcome: MessageSendOutcome, *, replay: bool = False,
    ) -> DeliveryReceipt:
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
                return self._unknown_receipt(row)
            if not replay:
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
        return self._unknown_receipt(row)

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
                artifact_id=row.id, expected=(row.version, row.checksum),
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
            agent_ids=() if self._agent_id is None else (self._agent_id,),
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

    async def _register_workspace_path(self, value: object) -> str:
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
        return artifact_id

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
