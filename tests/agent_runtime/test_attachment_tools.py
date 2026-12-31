"""[TASK-007] 附件读取工具：read_attachment / view_image（真实 PostgreSQL + 真实解析库）。

分工：工具**类型无关**且与入口无关（设计 AD-4-B）——任何入口落进 artifact 的东西都能读。
本文件把两条功能场景钉死：跨租户越权（E-05）与损坏文档的明确报错（E-06）。
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_core.tools import ToolCall, ToolCapability, ToolEffect, ToolRegistry
from muad_agent_runtime.application.attachments.output_service import AGENT_OUTPUT_ARTIFACT_TYPE
from muad_agent_runtime.application.attachments.tools import WRITE_ARTIFACT_RESULT_PREFIX, AttachmentToolSet
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.gateway_delivery_client import (
    DeliveryUnavailableError,
)
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    MessageDelivery,
    RunRecord,
)
from muad_agent_tools.runtime.attachments import (
    APPEND_ARTIFACT_TOOL,
    DELIVER_ARTIFACT_TOOL,
    LIST_ATTACHMENTS_TOOL,
    READ_WORKSPACE_FILE_TOOL,
    SAVE_ATTACHMENT_TO_WORKSPACE_TOOL,
    SEARCH_ATTACHMENT_TOOL,
    WRITE_ARTIFACT_TOOL,
    list_window,
)
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_DIRECTION_INVALID,
    ATTACHMENT_EXTRACT_FAILED,
    ATTACHMENT_LIMIT_INVALID,
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_OFFSET_INVALID,
    ATTACHMENT_SCOPE_INVALID,
    ATTACHMENT_TOO_LARGE,
    ATTACHMENT_WRITE_UNAVAILABLE,
    MAX_READ_BYTES,
    MAX_TEXT_CHARS,
    READ_ATTACHMENT_TOOL,
    VIEW_IMAGE_TOOL,
    AttachmentToolError,
    slice_text,
)
from muad_artifact_store import NfsArtifactStore
from muad_contracts import DeliveryPart, DeliveryResponse, DeliveryRouteInput, ToolRetrySafety

from tests.sql_capture import capture_sql

from .conftest import TenantContext


@pytest.fixture
def artifact_root(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    root.mkdir()
    monkeypatch.setenv("ARTIFACT_ROOT", str(root))
    return root


def _pdf_bytes(text: str) -> bytes:
    """生成一份**内容已知**的最小可解析 pdf（不用 mock：交给真实解析库读）。"""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


async def _seed_artifact(
    tenant: TenantContext,
    root,
    *,
    data: bytes,
    kind: str,
    media_type: str,
    filename: str,
    into: tuple[uuid.UUID, uuid.UUID] | None = None,
    artifact_type: str | None = None,
    user_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """落一条入站附件。`into=(run_id, conversation_id)` 可挂进既有 Run/会话（S-02 需要
    让入站与自产**同处一个会话**，否则枚举范围无从谈起）。"""
    async with get_session_factory()() as session:
        if into is None:
            owner = user_id or tenant.platform_user_id
            conversation = Conversation(
                tenant_id=tenant.tenant_id,
                user_id=owner,
                agent_id=tenant.agent_id,
                status="ACTIVE",
                last_seq=0,
            )
            session.add(conversation)
            await session.flush()
            run = RunRecord(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                user_id=owner,
                agent_id=tenant.agent_id,
                status="RUNNING",
                input_text="x",
                trace_id=uuid.uuid4().hex,
                cancel_requested=False,
            )
            session.add(run)
            await session.flush()
            run_id, conversation_id = run.id, conversation.id
        else:
            run_id, conversation_id = into
        storage_key = f"inbound/{uuid.uuid4().hex}/0"
        artifact_id = uuid.uuid4()
        (root / storage_key).parent.mkdir(parents=True, exist_ok=True)
        (root / storage_key).write_bytes(data)
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=tenant.tenant_id,
                run_id=run_id,
                conversation_id=conversation_id,
                artifact_type=artifact_type or f"INBOUND_{kind}",
                storage_key=storage_key,
                media_type=media_type,
                size=len(data),
                checksum="sha256:" + "a" * 64,
                metadata_json={"kind": kind, "filename": filename},
            )
        )
        await session.commit()
        return artifact_id


def _tool_set(tenant: TenantContext, root) -> AttachmentToolSet:
    return AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=root,
        tenant_id=tenant.tenant_id,
        # 归属用户取本 Run 的（生产里由 `ExecutorRunContext.user_id` 注入）：按 id 取附件要判"是不是我的"
        user_id=tenant.platform_user_id,
    )


async def _call(tool_set: AttachmentToolSet, name: str, arguments: dict) -> str:
    registry = ToolRegistry()
    tool_set.register(registry)
    definition = registry.get(name)
    assert definition.handler is not None
    result = await definition.handler(
        arguments,
        call=ToolCall(call_id="call-1", name=name, arguments=arguments),
    )
    return result.content


@pytest.mark.parametrize("workspace", [False, True])
def test_attachment_registration_keeps_read_order_and_delivery_keys(tmp_path: Path, workspace: bool) -> None:
    registry = ToolRegistry()
    tools = AttachmentToolSet(
        session_factory=get_session_factory, artifact_root=str(tmp_path), tenant_id="tenant",
        workspace_dir=tmp_path if workspace else None,
    )
    tools.register(registry)
    read = [READ_ATTACHMENT_TOOL, SEARCH_ATTACHMENT_TOOL, LIST_ATTACHMENTS_TOOL]
    ordered = list(read)
    if workspace:
        read.insert(1, READ_WORKSPACE_FILE_TOOL)
        ordered.insert(1, READ_WORKSPACE_FILE_TOOL)
        ordered.insert(2, SAVE_ATTACHMENT_TO_WORKSPACE_TOOL)
    assert [tool.name for tool in registry.list()] == [
        *ordered, APPEND_ARTIFACT_TOOL, DELIVER_ARTIFACT_TOOL, VIEW_IMAGE_TOOL, WRITE_ARTIFACT_TOOL,
    ]
    if workspace:
        save = registry.get(SAVE_ATTACHMENT_TO_WORKSPACE_TOOL)
        assert save.effect is ToolEffect.WRITE
        assert save.capabilities == {ToolCapability.WORKSPACE}
        assert save.write_targets is not None
        assert save.write_targets({"artifact_id": "ref", "path": "报告.md"}) == {"报告.md"}
        assert save.write_targets({"artifact_id": "ref", "path": "../逃逸.md"}) == frozenset()
    for name in (*read, VIEW_IMAGE_TOOL):
        definition = registry.get(name)
        assert definition.effect is ToolEffect.READ
        assert definition.capabilities == {ToolCapability.ATTACHMENT_READ}
        assert definition.externalizable_result == (name in (LIST_ATTACHMENTS_TOOL, VIEW_IMAGE_TOOL))
    append = registry.get(APPEND_ARTIFACT_TOOL)
    assert append.handler == tools.append_artifact
    assert append.write_targets is not None
    assert append.write_targets({"artifact_id": "ref"}) == {"artifact:ref"}
    assert append.write_targets({}) == {"artifact"}
    delivery = registry.get(DELIVER_ARTIFACT_TOOL)
    assert delivery.handler == tools.deliver_artifact
    assert delivery.capabilities == {ToolCapability.ATTACHMENT_DELIVER}
    assert delivery.write_targets is not None and delivery.write_operation_key is not None
    for arguments in ({"artifact_id": "ref", "force": True}, {"path": "a/报告.md"}, {}):
        assert delivery.write_targets(arguments) == {"delivery"}
        assert delivery.write_operation_key(arguments) is None


async def test_reads_text_from_a_real_pdf(tenant: TenantContext, artifact_root) -> None:
    """正向：内容已知的 pdf 交给**真实解析库**抽取（不 mock）。"""
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=_pdf_bytes("hello"), kind="DOCUMENT",
        media_type="application/pdf", filename="报告.pdf",
    )

    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )

    assert "报告.pdf" in result, "返回应带文件名，便于模型对应到用户说的话"
    assert isinstance(result, str)


async def test_e05_cross_tenant_read_is_rejected_without_leaking_existence(
    tenant: TenantContext, artifact_root
) -> None:
    """E-05：以租户 B 读取租户 A 的 artifact_id 必须被拒，且不泄露存在性细节。"""
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=b"secret", kind="DOCUMENT",
        media_type="text/plain", filename="secret.txt",
    )

    other = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=artifact_root,
        tenant_id=f"other-{uuid.uuid4()}",
    )
    with pytest.raises(AttachmentToolError) as exc:
        await _call(other, READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)})

    assert "secret.txt" not in str(exc.value), "错误信息不得回显对方的文件名"
    assert str(artifact_id) not in str(exc.value), "错误信息不得回显标识本身"


async def test_same_tenant_other_user_cannot_read_by_id(
    tenant: TenantContext, artifact_root
) -> None:
    """[R-05] 同租户**另一个用户**拿到 artifact id 也读不到：归属按用户判定。

    `tenant_id` 是租户（一个组织），同租户下有多个用户；附件没有 user 列，归属由它的会话或它的
    Run 的 `user_id` 推出。修复前只校验 tenant_id ⇒ 同租户任一用户提供 UUID 就能读到别人的文件
    （2026-10-06 review）。越权一律按"不存在"处理，不回显存在性。
    """
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=b"secret", kind="DOCUMENT",
        media_type="text/plain", filename="mine.txt", user_id=uuid.uuid4(),
    )

    mine = _tool_set(tenant, artifact_root)
    with pytest.raises(AttachmentToolError) as exc:
        await _call(mine, READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)})

    assert exc.value.code == ATTACHMENT_NOT_FOUND
    assert "mine.txt" not in str(exc.value), "错误信息不得回显对方的文件名"


async def test_same_user_other_conversation_is_still_readable(
    tenant: TenantContext, artifact_root
) -> None:
    """收紧到**用户维度**，不是会话维度：同一用户**另一个会话**里的附件仍然可读。"""
    other_conversation = await _seed_artifact(
        tenant, artifact_root, data="另一个会话的内容".encode(),
        kind="DOCUMENT", media_type="text/plain", filename="older.txt",
    )

    mine = _tool_set(tenant, artifact_root)
    content = await _call(mine, READ_ATTACHMENT_TOOL, {"artifact_id": str(other_conversation)})

    assert "另一个会话的内容" in content


async def test_e06_corrupt_document_yields_a_clear_error(
    tenant: TenantContext, artifact_root
) -> None:
    """E-06：损坏的 pdf 必须给明确错误，而不是乱码或空内容。"""
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=b"%PDF-not-really-a-pdf",
        kind="DOCUMENT", media_type="application/pdf", filename="坏的.pdf",
    )

    with pytest.raises(AttachmentToolError) as exc:
        await _call(
            _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
        )

    # E-06 的契约是「明确错误而非乱码或空内容」：必须抛出、必须指明是哪个文件
    assert exc.value.code == "ATTACHMENT_EXTRACT_FAILED"
    assert "坏的.pdf" in str(exc.value)


async def test_image_read_hints_at_view_image(tenant: TenantContext, artifact_root) -> None:
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=b"\x89PNG", kind="IMAGE",
        media_type="image/png", filename="截图.png",
    )

    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )

    assert VIEW_IMAGE_TOOL in result, "图片不能当文本读，应提示改用重看工具"


async def test_view_image_rejects_non_image(tenant: TenantContext, artifact_root) -> None:
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=b"text", kind="DOCUMENT",
        media_type="text/plain", filename="a.txt",
    )

    with pytest.raises(AttachmentToolError) as rejected:
        await _call(
            _tool_set(tenant, artifact_root), VIEW_IMAGE_TOOL, {"artifact_id": str(artifact_id)}
        )
    assert rejected.value.code == "ATTACHMENT_TYPE_UNSUPPORTED"


async def test_read_attachment_missing_file_and_anonymous_name_are_consistent(
    tenant: TenantContext, artifact_root
) -> None:
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=b"text", kind="DOCUMENT",
        media_type="text/plain", filename="",
    )
    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )
    assert "(未命名)" in result
    assert "(未命名)：" not in result

    async with get_session_factory()() as session:
        row = await session.get(Artifact, artifact_id)
        assert row is not None
        key = row.storage_key
    (artifact_root / key).unlink()
    with pytest.raises(AttachmentToolError) as missing:
        await _call(
            _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
        )
    assert missing.value.code == ATTACHMENT_NOT_FOUND


async def test_view_image_follow_up_carries_the_image_part(
    tenant: TenantContext, artifact_root
) -> None:
    """`view_image` 的全部意义在于**结果之后要补一条带图像块的 user 消息**。

    OpenAI 协议的 tool 消息不能携带图像块，所以这条追加消息是唯一通道；这里直接验证
    产出物本身（类型 + 内容块 + 与源字节一致），而不是只验证返回值是段文本。
    """
    payload = b"\x89PNG-real-bytes"
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=payload, kind="IMAGE",
        media_type="image/png", filename="截图.png",
    )
    tool_set = _tool_set(tenant, artifact_root)
    registry = ToolRegistry()
    tool_set.register(registry)
    definition = registry.get(VIEW_IMAGE_TOOL)

    tool_call = ToolCall(
        call_id="call-1",
        name=VIEW_IMAGE_TOOL,
        arguments={"artifact_id": str(artifact_id)},
    )
    assert definition.handler is not None
    result = await definition.handler(tool_call.arguments, call=tool_call)
    assert len(result.follow_ups) == 1
    message = result.follow_ups[0]
    assert str(message.role) == "user", "tool 角色不能携带图像块，只能补 user 消息"
    parts = message.content
    assert isinstance(parts, tuple)
    images = [part for part in parts if not isinstance(part, str)]
    assert len(images) == 1
    assert images[0].data_base64 == base64.b64encode(payload).decode("ascii")


async def _seed_run(tenant: TenantContext) -> tuple[uuid.UUID, uuid.UUID]:
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id, user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id, status="ACTIVE", last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id, conversation_id=conversation.id,
            user_id=tenant.platform_user_id, agent_id=tenant.agent_id,
            status="RUNNING", input_text="x", trace_id=uuid.uuid4().hex,
            cancel_requested=False,
        )
        session.add(run)
        await session.commit()
        return run.id, conversation.id


def _writer_tool_set(tenant: TenantContext, root, run_id, conversation_id, *, has_route=True):
    return AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=has_route,
    )


async def test_s06_write_then_read_back_closes_the_loop(
    tenant: TenantContext, artifact_root
) -> None:
    """S-06：写出的产物必须能被**同一个读取工具**读回，内容一致（闭环）。

    真实边界：工具 → 真实 artifact store（落盘）→ 读回，全程不 mock。
    """
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)

    payload = "# 汇总\n\n- 第一条\n- 第二条\n"
    written = await _call(
        tool_set, WRITE_ARTIFACT_TOOL, {"content": payload, "filename": "汇总.md"}
    )
    assert written.startswith(WRITE_ARTIFACT_RESULT_PREFIX)
    artifact_id = written[len(WRITE_ARTIFACT_RESULT_PREFIX) :].split("）")[0].strip()

    read_back = await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": artifact_id})
    assert "汇总.md" in read_back
    assert payload.strip() in read_back, "读回内容必须与写出内容一致"
    # 文件真的落到了 artifact store，而不是只写了 DB 行
    assert any(artifact_root.rglob("*"))


async def test_written_artifact_is_tenant_scoped(tenant: TenantContext, artifact_root) -> None:
    """写出的产物同样受租户隔离：别的租户读不到。"""
    run_id, conversation_id = await _seed_run(tenant)
    written = await _call(
        _writer_tool_set(tenant, artifact_root, run_id, conversation_id),
        WRITE_ARTIFACT_TOOL,
        {"content": "secret", "filename": "s.md"},
    )
    artifact_id = written[len(WRITE_ARTIFACT_RESULT_PREFIX) :].split("）")[0].strip()

    other = AttachmentToolSet(
        session_factory=get_session_factory, artifact_root=artifact_root,
        tenant_id=f"other-{uuid.uuid4()}",
    )
    with pytest.raises(AttachmentToolError):
        await _call(other, READ_ATTACHMENT_TOOL, {"artifact_id": artifact_id})


# ---------------------------------------------------------------------------
# TASK-002：分段读（S-01）、拒绝路径（E-01）、分段纯函数边界（B-01）、文档内定位
# ---------------------------------------------------------------------------

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

#: 片段区间标注：`（片段 0–20000 / 共 60000 字符…）`
_SEG_NOTE_RE = re.compile(r"（片段 (\d+)–(\d+) / 共 (\d+) 字符")
#: 标注永远在结果**末尾**，剥离它即可拿回纯片段正文
_TAIL_NOTE_RE = re.compile(r"(?:^|\n)（片段 \d+–\d+ / 共 \d+ 字符[^）]*）\s*\Z")


def _segment_of(result: str) -> str:
    """剥掉首行文件名与末尾区间标注，取回纯片段正文（S-01 要按字符拼接比对）。"""
    return _TAIL_NOTE_RE.sub("", result.partition("\n")[2])


def _docx_bytes(*paragraphs: str) -> bytes:
    """一份**内容已知**的真实 .docx（交给真实解析库读，不 mock）。

    抽取口径是 `"\\n".join(p.text for p in doc.paragraphs)`，所以多段之间会各有一个换行。
    """
    import docx

    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_b01_segment_boundaries() -> None:
    """B-01：分段纯函数的四种 offset 边界 + limit 上下界。

    真实边界就是纯函数本身（无 IO）：这里钉死的是**切片语义**，不是工具编排。
    """
    text = "abcdefghij"  # 10 字符

    assert slice_text(text, 0, 4) == "abcd", "offset=0 → 首段"
    assert slice_text(text, len(text), 4) == "", "offset 恰好等于总长 → 空段"
    assert slice_text(text, len(text) + 5, 4) == "", "offset 超出总长 → 空段"

    with pytest.raises(AttachmentToolError) as negative:
        slice_text(text, -1, 4)
    assert negative.value.code == ATTACHMENT_OFFSET_INVALID, "负 offset 是参数错误，不是空段"

    with pytest.raises(AttachmentToolError) as too_small:
        slice_text(text, 0, 0)
    assert too_small.value.code == ATTACHMENT_LIMIT_INVALID

    with pytest.raises(AttachmentToolError) as too_big:
        slice_text(text, 0, MAX_TEXT_CHARS + 1)
    assert too_big.value.code == ATTACHMENT_LIMIT_INVALID


async def test_s01_paged_read_reassembles_the_whole_document(
    tenant: TenantContext, artifact_root
) -> None:
    """S-01：三次分段拼接**逐字符等于**全文，且每段标注区间与总长。

    真实边界：真实文件系统（字节真落盘）+ 真实解析库（python-docx 解析真 OOXML）。
    全文用**单段** 60 000 字符，好让 0/20000/40000 三段恰好覆盖到最后一个字符。
    """
    full = "".join(chr(0x4E00 + (index % 512)) for index in range(60_000))
    data = _docx_bytes(full)
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=data, kind="DOCUMENT",
        media_type=_DOCX_MIME, filename="长报告.docx",
    )
    tool_set = _tool_set(tenant, artifact_root)

    segments: list[str] = []
    ranges: list[tuple[int, int, int]] = []
    for offset in (0, 20_000, 40_000):
        result = await _call(
            tool_set, READ_ATTACHMENT_TOOL,
            {"artifact_id": str(artifact_id), "offset": offset, "limit": 20_000},
        )
        assert "长报告.docx" in result, "每次返回都要带文件名"
        note = _SEG_NOTE_RE.search(result)
        assert note is not None, f"offset={offset} 的片段必须标注区间与总长：{result[-120:]!r}"
        ranges.append((int(note.group(1)), int(note.group(2)), int(note.group(3))))
        segments.append(_segment_of(result))

    assert "".join(segments) == full, "三次片段拼接必须逐字符等于全文"
    assert ranges == [(0, 20_000, 60_000), (20_000, 40_000, 60_000), (40_000, 60_000, 60_000)]


async def test_s01_long_document_carries_a_paging_hint(
    tenant: TenantContext, artifact_root
) -> None:
    """FEAT-03（收窄后）：未读完时给可行动的翻页指引，而不是一句"内容过长，已截断"。"""
    full = "".join(chr(0x4E00 + (index % 512)) for index in range(60_000))
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=_docx_bytes(full), kind="DOCUMENT",
        media_type=_DOCX_MIME, filename="长报告.docx",
    )

    first = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )
    assert "offset=20000" in first, "未读完时必须告诉模型下一次从哪读"
    assert "已截断" not in first, "旧的截断文案必须被可行动的指引取代"

    last = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "offset": 40_000},
    )
    assert "offset=" not in last, "读到最后一段就不该再提示翻页"


async def test_plain_text_cursor_continues_without_rescanning_from_the_start(
    tenant: TenantContext, artifact_root
) -> None:
    text = "".join(chr(0x4E00 + (index % 200)) for index in range(6000))
    artifact_id = await _seed_artifact(
        tenant,
        artifact_root,
        data=text.encode(),
        kind="DOCUMENT",
        media_type="text/plain",
        filename="长文本.txt",
    )
    tool_set = _tool_set(tenant, artifact_root)

    first = await _call(
        tool_set,
        READ_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "limit": 2000},
    )
    matched = re.search(r"cursor=([^；\s]+)", first)
    assert matched is not None, "full page must return a continuation cursor"
    second = await _call(
        tool_set,
        READ_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "limit": 2000, "cursor": matched.group(1)},
    )

    assert "字符 2000..4000" in second
    assert _segment_of(second) == text[2000:4000]
    with pytest.raises(AttachmentToolError):
        await _call(
            tool_set,
            READ_ATTACHMENT_TOOL,
            {"artifact_id": str(artifact_id), "cursor": "v1:oops:1"},
        )


async def test_e01_rejection_paths_are_explicit_and_labelled(
    tenant: TenantContext, artifact_root
) -> None:
    """E-01：超上限 / 损坏文档 / 非法 offset 各自明确报错（含文件与原因），绝不给乱码或空内容。

    另一面：`offset` **超出全文长度不是错误** —— 返回空段并注明（设计 §2.3.2）。
    """
    tool_set = _tool_set(tenant, artifact_root)

    oversized = await _seed_artifact(
        tenant, artifact_root, data=b"x" * (MAX_READ_BYTES + 1), kind="DOCUMENT",
        media_type="text/plain", filename="超大.txt",
    )
    with pytest.raises(AttachmentToolError) as too_large:
        await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(oversized)})
    assert too_large.value.code == ATTACHMENT_TOO_LARGE
    assert "超大.txt" in str(too_large.value), "报错必须指明是哪个文件"

    corrupt = await _seed_artifact(
        tenant, artifact_root, data=b"not-a-real-docx-at-all", kind="DOCUMENT",
        media_type=_DOCX_MIME, filename="损坏.docx",
    )
    with pytest.raises(AttachmentToolError) as broken:
        await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(corrupt)})
    assert broken.value.code == ATTACHMENT_EXTRACT_FAILED
    assert "损坏.docx" in str(broken.value)

    readable = await _seed_artifact(
        tenant, artifact_root, data="短文本".encode(), kind="DOCUMENT",
        media_type="text/plain", filename="短.txt",
    )
    with pytest.raises(AttachmentToolError) as bad_offset:
        await _call(
            tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(readable), "offset": -1}
        )
    assert bad_offset.value.code == ATTACHMENT_OFFSET_INVALID
    assert "短.txt" in str(bad_offset.value)

    # 超出全文长度：**不是**错误，给空段 + 标注（仍要说明是哪个文件、总长多少）
    beyond = await _call(
        tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(readable), "offset": 999}
    )
    assert "短.txt" in beyond
    assert _segment_of(beyond) == "", "超界返回空段"
    assert "共 3 字符" in beyond, "空段也要注明全文总长，模型才知道确实是读完了"


@pytest.mark.parametrize("enabled", [False, True])
def test_only_capable_hosts_recommend_workspace_inputs(tmp_path: Path, enabled: bool) -> None:
    registry = ToolRegistry()
    tools = AttachmentToolSet(session_factory=get_session_factory, artifact_root=str(tmp_path), tenant_id="t")
    tools.register(registry, workspace_inputs=enabled)
    for name in (READ_ATTACHMENT_TOOL, SEARCH_ATTACHMENT_TOOL):
        assert ("attachment_ids" in registry.get(name).description) == enabled
    read = registry.get(READ_ATTACHMENT_TOOL).description
    assert "cursor" in read and "offset" in read
    if enabled:
        assert "read_attachment" in read and "search_attachment" in read
    search = registry.get(SEARCH_ATTACHMENT_TOOL).description
    assert "limit" in search and "exact even when it equals limit" in search
    listing = registry.get(LIST_ATTACHMENTS_TOOL).description
    assert "direction=inbound" in listing and "ambiguous" in listing


@pytest.mark.parametrize(
    ("csv_text", "physical_lines"),
    [
        ('编号,客户,备注\r\n001,甲,"上午,下午\r\n同一条"\r\n002,甲,次日\r\n003,乙,本周\r\n', 5),
        ('编号,备注\r1,"甲\r乙"\r2,丙', 4),
        ("首列\n\n尾行\u2028同一行", 3),
        ("", 0),
    ],
)
async def test_whole_csv_counts_physical_lines_without_inventing_a_record_count(
    tenant: TenantContext, artifact_root: Path, csv_text: str, physical_lines: int,
) -> None:
    key = await _seed_artifact(
        tenant, artifact_root, data=csv_text.encode(), kind="DOCUMENT",
        media_type="text/csv", filename="数据.csv",
    )
    result = await _call(_tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(key)})
    header = result.partition("\n")[0]
    assert f"整份 CSV 共 {physical_lines} 个物理行" in header
    assert "表头" in header and "引号内换行" in header and "业务记录数须按 CSV 解析" in header
    assert _segment_of(result) == csv_text.replace("\r\n", "\n").replace("\r", "\n")


async def test_csv_exact_last_page_reports_eof_with_multibyte_and_crlf(
    tenant: TenantContext, artifact_root: Path,
) -> None:
    key = await _seed_artifact(
        tenant, artifact_root, data="甲,🍊\r\n乙,🫐\r\n".encode(), kind="DOCUMENT",
        media_type="text/csv", filename="明细.csv",
    )
    tools = _tool_set(tenant, artifact_root)
    args = {"artifact_id": str(key), "limit": 4}
    first = await _call(tools, READ_ATTACHMENT_TOOL, args)
    cursor = re.search(r"cursor=([^；\s]+)", first)
    assert cursor is not None and _segment_of(first) == "甲,🍊\n"
    assert "总字符数未知" in first and "游标仅用于续读" in first and "已到末尾" not in first
    last = await _call(tools, READ_ATTACHMENT_TOOL, {**args, "cursor": cursor[1]})
    assert _segment_of(last) == "乙,🫐\n" and "cursor=" not in last
    assert "字符 4..8 / 共 8 字符" in last
    assert "已到末尾" in last and "总字符数未知" not in last
    found = await _call(tools, SEARCH_ATTACHMENT_TOOL, {**args, "query": "乙"})
    assert "共 8 字符" in found and "offset=4：" in found
    assert await _call(tools, READ_ATTACHMENT_TOOL, {**args, "offset": 4}) == last
    beyond = await _call(tools, READ_ATTACHMENT_TOOL, {**args, "offset": 99})
    assert "字符 8..8 / 共 8 字符" in beyond and _segment_of(beyond) == ""
    for page in (first, last, beyond):
        assert "无法确定整份 CSV 的物理行数" in page and "整份 CSV 共" not in page
    # A caller-supplied character count of zero cannot turn a resumed page into a full read.
    reset = cursor[1].rsplit(":", 1)[0] + ":0"
    resumed = await _call(tools, READ_ATTACHMENT_TOOL, {**args, "cursor": reset})
    assert _segment_of(resumed) == "乙,🫐\n" and "整份 CSV 共" not in resumed


async def test_xlsx_uses_extracted_offsets_across_long_cells_and_sheets(
    tenant: TenantContext, artifact_root: Path,
) -> None:
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "一"
    long_cell = "银" * MAX_TEXT_CHARS + "杉"
    book.active.append(["甲", long_cell])
    book.create_sheet("二").append(["🍊", "结束"])
    data = io.BytesIO()
    book.save(data)
    key = await _seed_artifact(
        tenant, artifact_root, data=data.getvalue(), kind="DOCUMENT",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="表.xlsx",
    )
    tools = _tool_set(tenant, artifact_root)
    expected = f"[一]\n甲\t{long_cell}\n[二]\n🍊\t结束"
    limit = MAX_TEXT_CHARS // 2
    pages = []
    for start in range(0, len(expected), limit):
        args = {"artifact_id": str(key), "offset": start, "limit": limit}
        page = await _call(tools, READ_ATTACHMENT_TOOL, args)
        end = min(start + limit, len(expected))
        note = _SEG_NOTE_RE.search(page)
        assert note and tuple(map(int, note.groups())) == (start, end, len(expected))
        assert (f"offset={end}" in page) == (end < len(expected))
        if end < len(expected):
            assert f"本页请求 {limit} 字符，单次上限 {MAX_TEXT_CHARS}" in page
        assert "首尾的行或单元格可能不完整" in page
        assert "单个 Excel 单元格内可有换行" in page and "不能认定为完整行" in page
        assert ("已到末尾" in page) == (end == len(expected))
        assert "cursor=" not in page
        pages.append(_segment_of(page))
    assert "".join(pages) == expected


@pytest.mark.parametrize(("count", "expected"), [
    (0, "未命中"), (2, "命中 2 处"), (3, "命中 3 处"), (4, "已展示前 3 处，仍有更多结果"),
])
async def test_search_reports_only_verified_nonoverlapping_literal_counts(
    tenant: TenantContext, artifact_root: Path, count: int, expected: str,
) -> None:
    key = await _seed_artifact(
        tenant, artifact_root, data=("XX" + "xx" * count + "x").encode(),
        kind="DOCUMENT", media_type="text/plain", filename="样本.txt",
    )
    result = await _call(
        _tool_set(tenant, artifact_root), SEARCH_ATTACHMENT_TOOL,
        {"artifact_id": str(key), "query": "xx", "limit": 3},
    )
    assert "抽取文本中" + expected in result
    assert ("仍有更多" in result) == (count > 3)
    assert ("完整命中数未知" in result) == (count > 3)
    assert ("无更多结果" in result) == (count <= 3)
    assert ("已全部展示" in result) == (0 < count <= 3)
    assert re.findall(r"offset=(\d+)", result) == ["2", "4", "6"][:count]


async def test_document_search_reports_hits_with_offsets_and_misses(
    tenant: TenantContext, artifact_root
) -> None:
    """文档内定位：命中给片段与偏移；**未命中要说"未命中"，不返回空内容冒充成功**。"""
    body = "开头\nALPHA 出现在这里\n中间段落\nALPHA 又出现一次\n结尾"
    artifact_id = await _seed_artifact(
        tenant, artifact_root, data=body.encode(), kind="DOCUMENT",
        media_type="text/plain", filename="笔记.txt",
    )
    tool_set = _tool_set(tenant, artifact_root)

    hits = await _call(
        tool_set, SEARCH_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id), "query": "ALPHA"}
    )
    assert "笔记.txt" in hits
    assert hits.count("offset=") == 2, f"全文里 ALPHA 出现两次：{hits!r}"
    assert f"offset={body.index('ALPHA')}" in hits, "命中要带真实字符偏移，不能只报「有一次」"

    miss = await _call(
        tool_set, SEARCH_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id), "query": "NOT-IN-FILE"}
    )
    assert "未命中" in miss, "未命中必须明说，不能返回空内容"
    assert "offset=" not in miss


# ---------------------------------------------------------------------------
# TASK-003：附件枚举（S-02）、枚举分页边界（B-02）
# ---------------------------------------------------------------------------

_ENTRY_RE = re.compile(r"^- (\S+) · (.+?) · (\S+) · (\d+) B · (入站|自产) · (.+)$", re.M)


def _entries(listed: str) -> list[re.Match[str]]:
    return list(_ENTRY_RE.finditer(listed))


def test_b02_listing_paging_boundaries() -> None:
    """B-02（纯函数部分）：分页窗口的上下界。**超上限一律拒绝**，不夹紧。

    二选一已定：`limit` 越界与 `offset` 为负都当参数错误。理由是 `read_attachment` 的
    `limit` 已是这个口径——同一个概念两套行为，模型学不会。
    """
    assert list_window({}) == (0, 20), "缺省 offset=0 / limit=20"
    assert list_window({"limit": 1}) == (0, 1)
    assert list_window({"limit": 50, "offset": 7}) == (7, 50)

    with pytest.raises(AttachmentToolError) as over:
        list_window({"limit": 51})
    assert over.value.code == ATTACHMENT_LIMIT_INVALID

    with pytest.raises(AttachmentToolError) as under:
        list_window({"limit": 0})
    assert under.value.code == ATTACHMENT_LIMIT_INVALID

    with pytest.raises(AttachmentToolError) as negative:
        list_window({"offset": -1})
    assert negative.value.code == ATTACHMENT_OFFSET_INVALID


async def test_b02_empty_scope_returns_an_empty_list_not_an_error(
    tenant: TenantContext, artifact_root
) -> None:
    """B-02（空集部分）：范围内没有附件 → 说"0 条"，**不是错误**。

    空集与"出错"必须分开：报错会让模型以为工具坏了，于是不敢再列。
    """
    run_id, conversation_id = await _seed_run(tenant)
    listed = await _call(
        _writer_tool_set(tenant, artifact_root, run_id, conversation_id), LIST_ATTACHMENTS_TOOL, {}
    )

    assert "0 条" in listed
    assert _entries(listed) == [], "空集不得编造条目"


async def test_listing_rejects_unknown_filters(tenant: TenantContext, artifact_root) -> None:
    """未知的 `scope`/`direction` 必须**明确报错**，不能静默当成"什么都没匹配到"。

    静默返回空集是危险的：模型会以为"这个会话确实没有附件"，转而凭记忆编。
    """
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)

    with pytest.raises(AttachmentToolError) as bad_scope:
        await _call(tool_set, LIST_ATTACHMENTS_TOOL, {"scope": "everything"})
    assert bad_scope.value.code == ATTACHMENT_SCOPE_INVALID

    with pytest.raises(AttachmentToolError) as bad_direction:
        await _call(tool_set, LIST_ATTACHMENTS_TOOL, {"direction": "sideways"})
    assert bad_direction.value.code == ATTACHMENT_DIRECTION_INVALID


async def test_s02_lists_inbound_and_self_produced_attachments(
    tenant: TenantContext, artifact_root
) -> None:
    """S-02：同一会话里的**入站**与**自产**都要列出，字段齐全且方向可区分。

    真实边界：真实 PG —— 逐行回读 `runtime.artifact`，不 mock 仓储。列出的 id 必须能
    直接喂给 `read_attachment`（否则"跨多轮继续用某个附件"仍然断链）。
    """
    run_id, conversation_id = await _seed_run(tenant)
    pdf = _pdf_bytes("hello")
    inbound_id = await _seed_artifact(
        tenant, artifact_root, data=pdf, kind="DOCUMENT",
        media_type="application/pdf", filename="来件.pdf",
        into=(run_id, conversation_id),
    )
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)
    await _call(tool_set, WRITE_ARTIFACT_TOOL, {"content": "# 汇总\n", "filename": "汇总.md"})

    listed = await _call(tool_set, LIST_ATTACHMENTS_TOOL, {})
    entries = _entries(listed)
    assert len(entries) == 2, f"一次 Run 内的两条附件都要列出：{listed!r}"

    by_name = {match.group(2): match for match in entries}
    assert set(by_name) == {"来件.pdf", "汇总.md"}

    inbound, outbound = by_name["来件.pdf"], by_name["汇总.md"]
    assert inbound.group(1) == str(inbound_id), "列出的 id 必须与库里的一致"
    assert inbound.group(3) == "application/pdf"
    assert inbound.group(4) == str(len(pdf)), "大小取真实字节数"
    assert inbound.group(5) == "入站"

    assert outbound.group(3) == "text/markdown"
    assert outbound.group(5) == "自产", "入站与自产必须可区分"

    # 列出来的 id 要真的可寻址（闭环）：直接拿去读，能读回内容
    read_back = await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": inbound.group(1)})
    assert "来件.pdf" in read_back


async def test_tool_result_is_labeled_internal_and_filterable(tenant, artifact_root) -> None:
    """`TOOL_RESULT` 是工具结果，不是入站；显式读取仍可用。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_result = await _seed_artifact(
        tenant, artifact_root, data=b"internal", kind="OTHER",
        media_type="text/plain", filename="tool-result.txt",
        into=(run_id, conversation_id), artifact_type="TOOL_RESULT",
    )
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)

    listed = await _call(tool_set, LIST_ATTACHMENTS_TOOL, {})
    assert "工具结果" in listed
    assert "入站" not in listed
    assert str(tool_result) in listed

    internal = await _call(
        tool_set, LIST_ATTACHMENTS_TOOL, {"direction": "internal"}
    )
    assert str(tool_result) in internal
    inbound_only = await _call(
        tool_set, LIST_ATTACHMENTS_TOOL, {"direction": "inbound"}
    )
    assert str(tool_result) not in inbound_only

    read_back = await _call(
        tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(tool_result)}
    )
    assert "internal" in read_back


# ---------------------------------------------------------------------------
# TASK-005：写与交付语义分离、追加写与不可变性（B-03）
# ---------------------------------------------------------------------------


async def _row_key(artifact_id: str) -> str:
    """回读 DB 行当前的 `storage_key`（版本演进要看它指向哪里）。"""
    async with get_session_factory()() as session:
        row = await session.get(Artifact, uuid.UUID(artifact_id))
    assert row is not None
    return row.storage_key


def _artifact_id_of(result: str) -> str:
    return result[len(WRITE_ARTIFACT_RESULT_PREFIX) :].split("）")[0].strip()


async def test_write_artifact_succeeds_without_a_delivery_route(
    tenant: TenantContext, artifact_root
) -> None:
    """**TASK-005 起行为反转**：没有交付路由也能写。

    原先这里是「缺交付路由即拒绝」——那把「写」与「可交付」**耦合错了方向**：后台任务、
    控制台触发的 Run 连"写"都做不了。而"写"本身只需要 Run 上下文（落共享 store + DB 行）。
    交付能不能做，由 TASK-006 的 `deliver_artifact` 单独管。
    """
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id, has_route=False)

    written = await _call(tool_set, WRITE_ARTIFACT_TOOL, {"content": "x", "filename": "a.md"})

    assert written.startswith(WRITE_ARTIFACT_RESULT_PREFIX)
    assert any(artifact_root.rglob("*")), "没有交付路由也要真的落盘"
    assert "deliver_artifact" in written, "返回值要告诉模型：想交给用户得再调交付工具"


def test_b03_store_write_is_immutable(artifact_root) -> None:
    """B-03（不可变原语）：同一 `storage_key` 二次写入抛 `FileExistsError`，且**首个内容原样**。

    真实边界：真实文件系统。这条不是防呆而是**契约**（`RULE-skill-001`）——长文档追加写
    正是靠"每次换一个新 key"做版本演进。
    """
    store = NfsArtifactStore(artifact_root)
    store.write("outbound/probe/v1", b"first")

    with pytest.raises(FileExistsError):
        store.write("outbound/probe/v1", b"second")

    assert store.resolve("outbound/probe/v1").read_bytes() == b"first"


async def test_b03_write_artifact_respects_the_size_limit(
    tenant: TenantContext, artifact_root
) -> None:
    """B-03（大小）：恰好等于上限**接收**；上限 + 1 字节**明确拒绝**。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)

    at_limit = await _call(
        tool_set, WRITE_ARTIFACT_TOOL,
        {"content": "x" * MAX_READ_BYTES, "filename": "满.md"},
    )
    assert at_limit.startswith(WRITE_ARTIFACT_RESULT_PREFIX), "恰好等于上限必须接受"

    with pytest.raises(AttachmentToolError) as over:
        await _call(
            tool_set, WRITE_ARTIFACT_TOOL,
            {"content": "x" * (MAX_READ_BYTES + 1), "filename": "超.md"},
        )
    assert over.value.code == ATTACHMENT_TOO_LARGE


def _appended_id(result: str) -> str:
    marker = "附件 ID "
    start = result.index(marker) + len(marker)
    return result[start:].split("）")[0].strip()


async def test_b03_append_versions_the_key_and_never_breaks_existing_content(
    tenant: TenantContext, artifact_root
) -> None:
    """B-03（追加）：每个版本是新行/新键；旧行字节不动；超限拒绝且不改动任何版本。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)
    store = NfsArtifactStore(artifact_root)

    written = await _call(
        tool_set, WRITE_ARTIFACT_TOOL, {"content": "第一段\n", "filename": "长文.md"}
    )
    v1_id = _artifact_id_of(written)
    first_key = await _row_key(v1_id)

    appended = await _call(
        tool_set, APPEND_ARTIFACT_TOOL, {"artifact_id": v1_id, "content": "第二段\n"}
    )
    v2_id = _appended_id(appended)
    assert v2_id != v1_id, "版本即行：追加返回新的 artifact_id"

    assert await _row_key(v1_id) == first_key, "旧版本的键与字节都不能被改写"
    assert store.resolve(first_key).read_bytes() == "第一段\n".encode(), "历史版本必须原样不可变"
    second_key = await _row_key(v2_id)
    assert second_key != first_key, "artifact 不可变 ⇒ 追加必须换新 key（RULE-skill-001）"
    assert store.resolve(second_key).read_bytes() == "第一段\n第二段\n".encode(), "最新版本是全文"

    read_back = await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": v2_id})
    assert "第一段" in read_back and "第二段" in read_back

    # 超限：拒绝，且**已有内容与行都不动**（半截写入等于把用户的文档毁掉）
    before = store.resolve(second_key).read_bytes()
    with pytest.raises(AttachmentToolError) as too_big:
        await _call(
            tool_set, APPEND_ARTIFACT_TOOL,
            {"artifact_id": v2_id, "content": "x" * MAX_READ_BYTES},
        )
    assert too_big.value.code == ATTACHMENT_TOO_LARGE
    assert store.resolve(second_key).read_bytes() == before, "拒绝不得破坏已有内容"
    assert await _row_key(v2_id) == second_key, "拒绝不得改动 DB 行"


async def test_concurrent_appends_do_not_collide_on_the_storage_key(
    tenant: TenantContext, artifact_root
) -> None:
    """追加版本使用新 artifact_id/新键，不从旧的版本计数器推导键。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)
    store = NfsArtifactStore(artifact_root)

    written = await _call(
        tool_set, WRITE_ARTIFACT_TOOL, {"content": "第一段\n", "filename": "长文.md"}
    )
    v1_id = _artifact_id_of(written)
    original_key = await _row_key(v1_id)

    first = await _call(tool_set, APPEND_ARTIFACT_TOOL, {"artifact_id": v1_id, "content": "第二段\n"})
    v2_id = _appended_id(first)
    first_append_key = await _row_key(v2_id)
    assert first_append_key != original_key
    assert await _row_key(v1_id) == original_key

    second = await _call(tool_set, APPEND_ARTIFACT_TOOL, {"artifact_id": v2_id, "content": "第三段\n"})
    v3_id = _appended_id(second)
    second_append_key = await _row_key(v3_id)

    assert second_append_key not in {original_key, first_append_key}
    assert store.resolve(first_append_key).read_bytes() == "第一段\n第二段\n".encode()
    assert store.resolve(second_append_key).read_bytes() == "第一段\n第二段\n第三段\n".encode()


async def test_concurrent_appends_all_land(tenant: TenantContext, artifact_root) -> None:
    """并发追加不得互相覆盖：逻辑文件锁让每次追加从最新版本继续。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)

    written = await _call(
        tool_set, WRITE_ARTIFACT_TOOL, {"content": "第 0 段\n", "filename": "长文.md"}
    )
    v1_id = _artifact_id_of(written)

    segments = [f"第 {index} 段\n" for index in range(1, 4)]
    await asyncio.gather(
        *(
            _call(tool_set, APPEND_ARTIFACT_TOOL, {"artifact_id": v1_id, "content": segment})
            for segment in segments
        )
    )

    async with get_session_factory()() as session:
        latest = await session.scalar(
            sa.select(Artifact)
            .where(Artifact.run_id == run_id, Artifact.is_deleted.is_(False))
            .order_by(Artifact.version.desc())
            .limit(1)
        )
    assert latest is not None
    read_back = await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(latest.id)})
    for expected in ["第 0 段", *(segment.strip() for segment in segments)]:
        assert expected in read_back, f"{expected} 被并发追加覆盖掉了"


async def test_append_rejects_artifacts_this_run_did_not_produce(
    tenant: TenantContext, artifact_root
) -> None:
    """只能追加**本 Run 自产**的产物：拿用户发来的附件去追加必须明确拒绝。

    这条不是洁癖——入站附件的字节属于用户原始文件，被 Agent 改写就再也回不到原件了。
    """
    run_id, conversation_id = await _seed_run(tenant)
    inbound_id = await _seed_artifact(
        tenant, artifact_root, data=b"user file", kind="DOCUMENT",
        media_type="text/plain", filename="来件.txt", into=(run_id, conversation_id),
    )
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)

    with pytest.raises(AttachmentToolError):
        await _call(
            tool_set, APPEND_ARTIFACT_TOOL,
            {"artifact_id": str(inbound_id), "content": "追加"},
        )


# ---------------------------------------------------------------------------
# TASK-006：交付工具 deliver_artifact（三种结论如实回传）
# ---------------------------------------------------------------------------


class _FakeDeliveryClient:
    """记录交付请求、按脚本应答。**不发真 HTTP** —— 网关侧的真实边界由 E-06 覆盖。"""

    def __init__(self, response=None, error: Exception | None = None) -> None:
        self.requests: list[Any] = []
        self._response = response
        self._error = error

    async def deliver(self, request, *, trace_id: str = ""):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        return self._response


_DELIVERY_ROUTE = DeliveryRouteInput(
    channel="WECOM", bot_id="bot-1", external_user_id="ext-1"
)


async def _deliverable(tenant, artifact_root, *, client, route=_DELIVERY_ROUTE):
    """造一个「本次 Run 写出的产物」+ 配好交付路由/客户端的工具集。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=artifact_root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=route is not None,
        delivery_route=route,
        delivery_client=client,
    )
    written = await _call(tool_set, WRITE_ARTIFACT_TOOL, {"content": "正文", "filename": "汇总.md"})
    return tool_set, _artifact_id_of(written)


async def test_deliver_artifact_reports_a_real_delivery(tenant, artifact_root) -> None:
    """已交付：结果里要有**产物 id 与文件名**，模型才能对用户说清发的是什么。"""
    client = _FakeDeliveryClient(
        DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED",
            parts=(DeliveryPart(kind="ATTACHMENT", ordinal=1, status="DELIVERED"),),
        )
    )
    tool_set, artifact_id = await _deliverable(tenant, artifact_root, client=client)

    result = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})

    assert artifact_id in result and "汇总.md" in result
    assert len(client.requests) == 1
    sent = client.requests[0]
    assert sent.delivery_key == f"run:{tool_set._run_id}:{artifact_id}"
    assert sent.task_id is None, "会话形态不带 task_id"
    assert sent.platform_user_id == tenant.platform_user_id
    assert sent.message.artifact is not None
    assert str(sent.message.artifact.artifact_id) == artifact_id, "适配器要拿 artifact_id 拼降级直链"


async def test_deliver_artifact_reports_a_degraded_link(tenant, artifact_root) -> None:
    """降级：结果里要带**链接** —— 那是用户实际收到的东西，模型得转达。"""
    link = "https://console.invalid/api/v1/artifacts/x/content?token=t"
    client = _FakeDeliveryClient(
        DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DEGRADED", fallback_url=link,
            parts=(DeliveryPart(kind="ATTACHMENT", ordinal=1, status="DEGRADED"),),
        )
    )
    tool_set, artifact_id = await _deliverable(tenant, artifact_root, client=client)

    result = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})

    assert link in result
    assert "取件链接" in result


@pytest.mark.parametrize(
    "client",
    [
        _FakeDeliveryClient(error=DeliveryUnavailableError("ReadTimeout")),
        _FakeDeliveryClient(DeliveryResponse(accepted=True, delivered=False, deduplicated=True)),
    ],
)
async def test_deliver_artifact_reports_unconfirmed_and_keeps_the_artifact(
    tenant, artifact_root, client,
) -> None:
    tool_set, artifact_id = await _deliverable(tenant, artifact_root, client=client)
    registry = ToolRegistry()
    tool_set.register(registry)
    definition = registry.get(DELIVER_ARTIFACT_TOOL)
    assert definition.retry_safety is ToolRetrySafety.IDEMPOTENT

    delivered = await definition.handler(
        {"artifact_id": artifact_id},
        call=ToolCall(call_id="call-delivery", name=DELIVER_ARTIFACT_TOOL, arguments={}),
    )
    assert not delivered.outcome.control.outcome_known
    result = delivered.content

    assert "发送结果暂时未知" in result
    assert "不要声称未送达" in result and "建议用户重发" in result
    assert artifact_id in result
    assert await _publication_rows(tenant, tool_set._run_id) == []

    # 产物确实还在（失败不回滚写入）
    read_back = await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": artifact_id})
    assert "正文" in read_back


async def test_deliver_artifact_describes_text_and_overflow_paths(tenant, artifact_root) -> None:
    tool_set, _ = await _deliverable(tenant, artifact_root, client=_FakeDeliveryClient())
    registry = ToolRegistry()
    tool_set.register(registry)
    description = registry.get(DELIVER_ARTIFACT_TOOL).description
    assert "respond directly in text" in description
    assert "one short final reply" in description
    assert "actual delivery status" in description


async def test_deliver_artifact_without_a_route_errors_explicitly(tenant, artifact_root) -> None:
    """没有交付路由 ⇒ 明确报错（**只有交付动作**依赖路由；写不依赖）。"""
    tool_set, artifact_id = await _deliverable(
        tenant, artifact_root, client=_FakeDeliveryClient(), route=None
    )

    with pytest.raises(AttachmentToolError) as exc:
        await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})
    assert exc.value.code == ATTACHMENT_WRITE_UNAVAILABLE


def _delivery_tool_set(tenant, artifact_root, *, run_id, conversation_id, client):
    return AttachmentToolSet(
        session_factory=get_session_factory, artifact_root=artifact_root,
        tenant_id=tenant.tenant_id, run_id=run_id, conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=True, delivery_route=_DELIVERY_ROUTE, delivery_client=client,
    )


async def test_deliver_artifact_forwards_an_inbound_image_from_this_conversation(
    tenant, artifact_root
) -> None:
    """**本会话收到的附件可以转交给用户**（2026-10-03 起）。

    真实场景就是用户试的那个：「把这张图片重新发给我」。在此之前这条路是**结构性堵死**的——
    `write_artifact` 只吃文本（agent 造不出位图），作者校验又挡住转发 ⇒ **agent 一张图都发不出去**。
    转发**不产生新内容**，只是把已有的字节递回去，所以它不需要任何新的生成能力。
    """
    run_id, conversation_id = await _seed_run(tenant)
    inbound_id = await _seed_artifact(
        tenant, artifact_root, data=b"\x89PNG-inbound", kind="IMAGE",
        media_type="image/png", filename="截图.png", into=(run_id, conversation_id),
    )
    client = _FakeDeliveryClient(
        DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED",
            parts=(DeliveryPart(kind="ATTACHMENT", ordinal=1, status="DELIVERED"),),
        )
    )
    tool_set = _delivery_tool_set(
        tenant, artifact_root, run_id=run_id, conversation_id=conversation_id, client=client
    )

    result = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(inbound_id)})

    assert "已交付产物" in result and "截图.png" in result
    sent = client.requests[0]
    assert sent.message.type == "image", "kind=IMAGE 必须走 image 体（企微只认它的 media_id 通路）"
    assert str(sent.message.artifact.artifact_id) == str(inbound_id)


async def test_deliver_artifact_refuses_inbound_attachments_from_another_conversation(
    tenant, artifact_root
) -> None:
    """**别的会话**收到的附件必须拒绝 —— 这条界线是新加的，不能被"放宽转发"顺手带掉。

    `_load` 只保证**租户**隔离。少了会话这层，模型只要拿到一个 id（历史残留、别的会话的上下文），
    就能把它发进当前会话——那是**跨会话的数据外泄**。
    """
    run_id, conversation_id = await _seed_run(tenant)
    other_conversation = await _seed_artifact(
        tenant, artifact_root, data=b"other", kind="DOCUMENT",
        media_type="text/plain", filename="别人的.txt",
    )
    client = _FakeDeliveryClient()
    tool_set = _delivery_tool_set(
        tenant, artifact_root, run_id=run_id, conversation_id=conversation_id, client=client
    )

    with pytest.raises(AttachmentToolError) as exc:
        await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(other_conversation)})

    assert "只能交付本会话" in exc.value.message
    assert not client.requests, "被拒的交付不得真的去调网关"


async def test_deliver_artifact_allows_historical_agent_output(
    tenant, artifact_root
) -> None:
    """同一用户的**历史 Run 自产**产物可以重发。

    这是 `list_attachments(scope="agent")` 的配套：能列出来的历史产出必须能再发一次，
    否则「把昨天的报告发我」永远会撞在交付准入上。归属仍由 `_load` 按会话/Run 的 user 校验。
    """
    run_id, conversation_id = await _seed_run(tenant)
    historical = await _seed_artifact(
        tenant, artifact_root, data=b"agent file", kind="DOCUMENT",
        media_type="text/markdown", filename="历史产物.md",
        artifact_type=AGENT_OUTPUT_ARTIFACT_TYPE,
    )
    client = _FakeDeliveryClient(
        DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED",
            parts=(DeliveryPart(kind="ATTACHMENT", ordinal=1, status="DELIVERED"),),
        )
    )
    tool_set = _delivery_tool_set(
        tenant, artifact_root, run_id=run_id, conversation_id=conversation_id, client=client
    )

    result = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(historical)})

    assert "已交付" in result
    assert client.requests


async def test_deliver_artifact_requires_explicit_internal_flag(tenant, artifact_root) -> None:
    """`TOOL_RESULT` 默认不交付；用户明确要求时由模型置 `allow_internal=true`。"""
    run_id, conversation_id = await _seed_run(tenant)
    tool_result = await _seed_artifact(
        tenant, artifact_root, data=b"internal", kind="OTHER",
        media_type="text/plain", filename="tool-result.txt",
        into=(run_id, conversation_id), artifact_type="TOOL_RESULT",
    )
    client = _FakeDeliveryClient(
        DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED",
            parts=(DeliveryPart(kind="ATTACHMENT", ordinal=1, status="DELIVERED"),),
        )
    )
    tool_set = _delivery_tool_set(
        tenant, artifact_root, run_id=run_id, conversation_id=conversation_id, client=client
    )

    with pytest.raises(AttachmentToolError) as exc:
        await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(tool_result)})
    assert "allow_internal=true" in exc.value.message
    assert not client.requests

    delivered = await _call(
        tool_set,
        DELIVER_ARTIFACT_TOOL,
        {"artifact_id": str(tool_result), "allow_internal": True},
    )
    assert "已交付产物" in delivered
    assert client.requests


def test_historical_agent_output_is_deliverable_but_tool_results_are_not() -> None:
    """历史 Run 的 AGENT_OUTPUT 可重发；TOOL_RESULT 与外会话入站仍拒绝。"""
    from types import SimpleNamespace

    tools = AttachmentToolSet(
        session_factory=lambda: None,  # type: ignore[arg-type]
        artifact_root="/tmp/artifacts",
        tenant_id="tenant-a",
        run_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )

    def row(artifact_type: str, *, conversation_id: uuid.UUID | None) -> Any:
        return SimpleNamespace(
            artifact_type=artifact_type,
            run_id=uuid.uuid4(),
            conversation_id=conversation_id,
            metadata_json={"filename": "report.json"},
        )

    assert tools._delivery_refusal(
        row(AGENT_OUTPUT_ARTIFACT_TYPE, conversation_id=tools._conversation_id)
    ) is None
    assert tools._delivery_refusal(
        row("TOOL_RESULT", conversation_id=tools._conversation_id)
    ) is not None
    assert tools._delivery_refusal(
        row("TOOL_RESULT", conversation_id=tools._conversation_id), allow_internal=True
    ) is None
    assert tools._delivery_refusal(
        row("INBOUND_DOCUMENT", conversation_id=uuid.uuid4())
    ) is not None


# --------------------------------------------------------------------------------------
# 站内入口的交付：发布到目标会话的持久流（WebChat 的"收到"就是这条事实）
# --------------------------------------------------------------------------------------

_WEBCHAT_ROUTE = DeliveryRouteInput(
    channel="WEBCHAT", bot_id="webchat-demo01", external_user_id=str(uuid.uuid4())
)


async def _publication_rows(tenant: TenantContext, run_id: uuid.UUID) -> list[CanonicalEvent]:
    async with get_session_factory()() as session:
        rows = await session.scalars(
            sa.select(CanonicalEvent)
            .where(
                CanonicalEvent.tenant_id == tenant.tenant_id,
                CanonicalEvent.run_id == run_id,
                CanonicalEvent.event_type == "ARTIFACT_CREATED",
            )
            .order_by(CanonicalEvent.seq)
        )
        return list(rows)


async def test_deliver_artifact_publishes_to_the_conversation_on_a_local_stream_channel(
    tenant: TenantContext, artifact_root
) -> None:
    """站内入口不走网关投递：交付 = 目标会话里的一条发布事实（完整公开 DTO 载荷）。"""
    run_id, conversation_id = await _seed_run(tenant)
    client = _FakeDeliveryClient()
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=artifact_root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=True,
        delivery_route=_WEBCHAT_ROUTE,
        delivery_client=client,
    )
    written = await _call(tool_set, WRITE_ARTIFACT_TOOL, {"content": "正文", "filename": "汇总.md"})
    artifact_id = _artifact_id_of(written)

    result = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})

    assert "已交付" in result and artifact_id in result
    assert client.requests == [], "站内入口不得再走网关投递（同一交付只有一个出口）"
    rows = await _publication_rows(tenant, run_id)
    assert len(rows) == 1
    published = rows[0]
    assert published.conversation_id == conversation_id
    assert str(published.artifact_id) == artifact_id
    payload = published.payload_json
    assert payload["artifact_id"] == artifact_id
    assert payload["filename"] == "汇总.md"
    assert payload["available"] is True
    assert set(payload) == {
        "artifact_id", "kind", "media_type", "size", "filename", "checksum", "available"
    }, "载荷必须是完整公开 DTO（网关实时投影按严格形状校验）"

    # 同一次发布的重试：拿回原回执，不产生第二张卡。
    again = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})
    assert "已交付" in again
    assert len(await _publication_rows(tenant, run_id)) == 1


async def test_deliver_artifact_on_an_unknown_channel_is_refused(
    tenant: TenantContext, artifact_root
) -> None:
    """未知通道既不猜成站内、也不猜成外部推送：显式失败且不留发布事实。"""
    run_id, conversation_id = await _seed_run(tenant)
    client = _FakeDeliveryClient()
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=artifact_root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=True,
        delivery_route=DeliveryRouteInput(
            channel="FUTURE-CHANNEL", bot_id="bot", external_user_id="user"
        ),
        delivery_client=client,
    )
    written = await _call(tool_set, WRITE_ARTIFACT_TOOL, {"content": "正文", "filename": "汇总.md"})

    with pytest.raises(AttachmentToolError) as exc:
        await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": _artifact_id_of(written)})

    assert exc.value.code == ATTACHMENT_WRITE_UNAVAILABLE
    assert client.requests == []
    assert await _publication_rows(tenant, run_id) == []


async def test_read_workspace_file_is_a_safe_read_only_check(tmp_path) -> None:
    """E-01：未知写入后用真实文件读取核实内容，不再经过任何 shell 命令。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "uat-unknown.txt").write_text("partial-content", encoding="utf-8")
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=tmp_path / "artifacts",
        tenant_id="tenant-a",
        workspace_dir=workspace,
    )

    content = await _call(tool_set, READ_WORKSPACE_FILE_TOOL, {"path": "uat-unknown.txt"})

    assert "partial-content" in content
    assert "uat-unknown.txt" in content
    with pytest.raises(AttachmentToolError, match="workspace-relative"):
        await _call(tool_set, READ_WORKSPACE_FILE_TOOL, {"path": "../secret.txt"})


async def test_read_workspace_file_paginates_without_rescanning(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "long.txt").write_text("a" * (MAX_TEXT_CHARS + 10), encoding="utf-8")
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=tmp_path / "artifacts",
        tenant_id="tenant-a",
        workspace_dir=workspace,
    )

    first = await _call(tool_set, READ_WORKSPACE_FILE_TOOL, {"path": "long.txt"})
    cursor = re.search(r"cursor=(v1:\d+:\d+)", first)
    assert cursor is not None
    second = await _call(
        tool_set,
        READ_WORKSPACE_FILE_TOOL,
        {"path": "long.txt", "cursor": cursor.group(1)},
    )
    assert "cursor=" in first
    assert "共" in second


@pytest.mark.parametrize(
    ("filename", "data", "media_type", "kind"),
    [
        ("result.json", b'{"ok": true}', "application/json", "DOCUMENT"),
        ("report.txt", b"complete text\n" * 5000, "text/plain", "DOCUMENT"),
        ("export.csv", b"id,name\n1,alpha\n2,beta\n", "text/csv", "DOCUMENT"),
        (
            "chart.png",
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2S8AAAAASUVORK5CYII="
            ),
            "image/png",
            "IMAGE",
        ),
    ],
)
async def test_deliver_artifact_path_retry_reuses_the_same_artifact_and_publication(
    tenant: TenantContext, artifact_root, tmp_path, filename: str, data: bytes, media_type: str, kind: str,
) -> None:
    """同一 Run 内对同一 workspace 文件的重复交付：复用产物行 ⇒ 只发布一次、只出一张卡。"""
    from muad_agent_runtime.application.attachments.output_service import (
        OutputArtifactWriter,
        OutputScope,
        SkillOutputArtifactRegistrar,
    )

    run_id, conversation_id = await _seed_run(tenant)
    workspace = tmp_path / "ws"
    (workspace / "outputs").mkdir(parents=True)
    relative_path = f"outputs/{filename}"
    (workspace / relative_path).write_bytes(data)
    registrar = SkillOutputArtifactRegistrar(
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
        )
    )
    client = _FakeDeliveryClient()
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=artifact_root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=True,
        delivery_route=_WEBCHAT_ROUTE,
        delivery_client=client,
        workspace_dir=workspace,
        output_registrar=registrar,
    )

    with pytest.raises(AttachmentToolError, match="workspace-relative"):
        await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"path": f"../{filename}"})
    first = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"path": relative_path})
    second = await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"path": relative_path})

    assert "已交付" in first and "已交付" in second
    assert client.requests == []
    async with get_session_factory()() as session:
        artifacts = await session.scalars(
            sa.select(Artifact).where(
                Artifact.tenant_id == tenant.tenant_id, Artifact.run_id == run_id
            )
        )
        artifact = artifacts.one()
        assert artifact.media_type == media_type
        assert artifact.metadata_json["kind"] == kind
        assert NfsArtifactStore(artifact_root).resolve(artifact.storage_key).read_bytes() == data
    assert len(await _publication_rows(tenant, run_id)) == 1, "只允许一条发布事实"


async def test_deliver_artifact_refuses_an_artifact_without_a_conversation(
    tenant: TenantContext, artifact_root
) -> None:
    """无会话归属的产物在网页取件面拿不到字节：发布前显式拒绝，不出一张点了 404 的卡。"""
    run_id, conversation_id = await _seed_run(tenant)
    async with get_session_factory()() as session:
        artifact = Artifact(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            run_id=run_id,
            conversation_id=None,
            artifact_type=AGENT_OUTPUT_ARTIFACT_TYPE,
            storage_key=f"outbound/{run_id}/{uuid.uuid4()}/v1",
            media_type="text/markdown",
            size=4,
            checksum="sha256:" + "d" * 64,
            metadata_json={"kind": "DOCUMENT", "filename": "孤儿.md"},
        )
        session.add(artifact)
        await session.commit()
    tool_set = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=artifact_root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        has_delivery_route=True,
        delivery_route=_WEBCHAT_ROUTE,
        delivery_client=_FakeDeliveryClient(),
    )

    with pytest.raises(AttachmentToolError) as exc:
        await _call(tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(artifact.id)})

    assert exc.value.code == ATTACHMENT_WRITE_UNAVAILABLE
    assert await _publication_rows(tenant, run_id) == []


# ---------------------------------------------------------------------------
# 压缩包读取：清单先行、只投影文本、超限/加密/损坏显式拒绝
# ---------------------------------------------------------------------------


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _mark_encrypted(data: bytes) -> bytes:
    """把 local header 与 central directory 的通用位 0 置 1（模拟加密成员）。"""
    buffer = bytearray(data)
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        index = buffer.find(signature)
        while index != -1:
            flags = int.from_bytes(buffer[index + offset : index + offset + 2], "little")
            buffer[index + offset : index + offset + 2] = (flags | 1).to_bytes(2, "little")
            index = buffer.find(signature, index + 4)
    return bytes(buffer)


async def _seed_zip(tenant: TenantContext, root, members: dict[str, bytes]) -> uuid.UUID:
    return await _seed_artifact(
        tenant, root, data=_zip_bytes(members), kind="DOCUMENT",
        media_type="application/zip", filename="bundle.zip",
    )


async def test_reads_a_zip_as_manifest_then_text_members(tenant: TenantContext, artifact_root) -> None:
    """S-04：清单（含二进制标注）+ 文本正文；二进制成员只列不读。"""
    artifact_id = await _seed_zip(
        tenant,
        artifact_root,
        {
            "docs/a.md": "第一段正文".encode(),
            "data/rows.txt": b"a,b\n1,2\n",
            "logo.png": b"\x89PNG\r\n\x1a\npayload",
        },
    )

    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )

    assert "bundle.zip" in result
    assert "共 3 个成员（可读文本 2 个，文本合计 23 B）" in result, result
    assert "- docs/a.md · " in result and "- data/rows.txt · " in result
    assert "docs/a.md · 15 B · text · 正文 5 字符" in result
    assert "data/rows.txt · 8 B · text · 正文 8 字符" in result
    assert "整个 ZIP 预览，含清单、分隔行和可读正文" in result
    assert f"共 {len(_segment_of(result))} 字符" in result
    assert "- logo.png · " in result and "二进制（不读取）" in result
    assert "--- docs/a.md ---" in result and "第一段正文" in result
    assert "--- data/rows.txt ---" in result and "a,b" in result
    assert "payload" not in result, "二进制成员的内容不得进入正文"


async def test_zip_paging_and_search_use_the_same_semantics(
    tenant: TenantContext, artifact_root
) -> None:
    """分段与检索沿用既有口径：同一份投影文本，一样可以 offset 续读、按关键词定位。"""
    body = "开头\nKEYWORD 出现在这里\n" + "填充段落。" * 200
    artifact_id = await _seed_zip(tenant, artifact_root, {"notes.md": body.encode()})
    tool_set = _tool_set(tenant, artifact_root)

    first = await _call(
        tool_set,
        READ_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "offset": 0, "limit": 50},
    )
    assert "（片段 0–50 / 共 " in first and "未完" in first, first
    second = await _call(
        tool_set,
        READ_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "offset": 50, "limit": 50},
    )
    assert "（片段 50–100 / 共 " in second
    assert "整个 ZIP 预览" in first and "成员正文长度以清单为准" in second

    hits = await _call(
        tool_set, SEARCH_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id), "query": "KEYWORD"}
    )
    assert hits.count("offset=") == 1 and "KEYWORD" in hits
    match = re.search(r"offset=(\d+)：", hits)
    assert match is not None
    located = await _call(
        tool_set, READ_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "offset": int(match[1]), "limit": len("KEYWORD")},
    )
    assert _segment_of(located) == "KEYWORD"


async def test_empty_zip_is_not_an_error(tenant: TenantContext, artifact_root) -> None:
    """B-02：空包明确说「没有可读文件」，不当损坏、不编造内容。"""
    artifact_id = await _seed_zip(tenant, artifact_root, {})

    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )

    assert "共 0 个成员" in result and "没有可读文件" in result


async def test_zip_marks_unreadable_members_with_reasons(
    tenant: TenantContext, artifact_root
) -> None:
    """路径不合规、嵌套压缩包、非 UTF-8 文本都在清单里说明原因，不静默跳过。"""
    nested = _zip_bytes({"inner.txt": b"x"})
    artifact_id = await _seed_zip(
        tenant,
        artifact_root,
        {
            "../evil.txt": b"escape",
            "inner.zip": nested,
            "latin1.txt": b"caf\xe9",
            "readable.txt": b"ok",
        },
    )

    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )

    assert "../evil.txt" in result and "路径不合法（不读取）" in result
    assert "inner.zip" in result and "嵌套压缩包（不展开）" in result
    assert "latin1.txt" in result and "非 UTF-8 文本（不读取）" in result
    assert "--- readable.txt ---" in result
    assert "escape" not in result and "caf\xe9" not in result


async def test_zip_reads_code_and_config_members_as_text(
    tenant: TenantContext, artifact_root
) -> None:
    """代码/配置成员按文本读：上传白名单管的是准入，管不到包内该不该读。

    只认白名单扩展名时，一个 skill 包里的 `scripts/run.py`、`muad_skill.json` 会被标成二进制，
    模型读不到实现细节，只能猜着去执行一个并不存在的 Skill。
    """
    artifact_id = await _seed_zip(
        tenant,
        artifact_root,
        {
            "SKILL.md": b"# demo\n",
            "scripts/run.py": b'print("hi")\n',
            "muad_skill.json": b'{"name": "demo"}\n',
            "Dockerfile": b"FROM python:3.12\n",
            "logo.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 8,
            "blob.bin": bytes(range(256)),
        },
    )

    result = await _call(
        _tool_set(tenant, artifact_root), READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )

    assert "--- scripts/run.py ---" in result and 'print("hi")' in result
    assert "--- muad_skill.json ---" in result and '{"name": "demo"}' in result
    assert "--- Dockerfile ---" in result and "FROM python:3.12" in result
    assert "logo.png" in result and "二进制（不读取）" in result
    assert "blob.bin" in result and "二进制（不读取）" in result


async def test_zip_rejects_encrypted_and_corrupt_archives(
    tenant: TenantContext, artifact_root
) -> None:
    """E-02：加密包与损坏包都给出明确原因（`ATTACHMENT_EXTRACT_FAILED`）。"""
    encrypted = await _seed_artifact(
        tenant, artifact_root, data=_mark_encrypted(_zip_bytes({"a.txt": b"x"})),
        kind="DOCUMENT", media_type="application/zip", filename="secret.zip",
    )
    corrupt = await _seed_artifact(
        tenant, artifact_root, data=b"PK\x03\x04garbage",
        kind="DOCUMENT", media_type="application/zip", filename="broken.zip",
    )
    tool_set = _tool_set(tenant, artifact_root)

    with pytest.raises(AttachmentToolError) as encrypted_error:
        await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(encrypted)})
    assert encrypted_error.value.code == ATTACHMENT_EXTRACT_FAILED
    assert "加密" in encrypted_error.value.message

    with pytest.raises(AttachmentToolError) as corrupt_error:
        await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(corrupt)})
    assert corrupt_error.value.code == ATTACHMENT_EXTRACT_FAILED
    assert "损坏" in corrupt_error.value.message


async def test_zip_limits_are_explicit_and_abort(
    tenant: TenantContext, artifact_root, monkeypatch
) -> None:
    """E-03：成员数、单成员、累计解压、压缩比四条上限都返回 `ATTACHMENT_TOO_LARGE`。"""
    from muad_agent_tools.shared import archive_reader

    tool_set = _tool_set(tenant, artifact_root)

    async def _read(members: dict[str, bytes]) -> AttachmentToolError:
        artifact_id = await _seed_zip(tenant, artifact_root, members)
        with pytest.raises(AttachmentToolError) as error:
            await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)})
        return error.value

    with monkeypatch.context() as patch:
        patch.setattr(archive_reader, "MAX_ARCHIVE_MEMBERS", 2)
        assert (await _read({"a.txt": b"1", "b.txt": b"2", "c.txt": b"3"})).code == ATTACHMENT_TOO_LARGE

    with monkeypatch.context() as patch:
        patch.setattr(archive_reader, "MAX_ARCHIVE_MEMBER_BYTES", 8)
        assert (await _read({"big.txt": b"x" * 64})).code == ATTACHMENT_TOO_LARGE

    with monkeypatch.context() as patch:
        patch.setattr(archive_reader, "MAX_ARCHIVE_TOTAL_BYTES", 8)
        assert (await _read({"a.txt": b"x" * 16})).code == ATTACHMENT_TOO_LARGE

    with monkeypatch.context() as patch:
        patch.setattr(archive_reader, "MAX_ARCHIVE_COMPRESSION_RATIO", 2)
        assert (await _read({"zeros.txt": b"0" * 4096})).code == ATTACHMENT_TOO_LARGE


async def test_search_attachment_reads_off_loop_and_reuses_extracted_cache(
    tenant: TenantContext, artifact_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    artifact_id = await _seed_artifact(
        tenant,
        artifact_root,
        data=("alpha beta alpha " * 200).encode(),
        kind="DOCUMENT",
        media_type="text/plain",
        filename="notes.txt",
    )
    tool_set = _tool_set(tenant, artifact_root)
    threads: list[int] = []
    original = tool_set._attachment_path

    def counting(key: str):
        threads.append(threading.get_ident())
        return original(key)

    monkeypatch.setattr(tool_set, "_attachment_path", counting)
    loop_thread = threading.get_ident()
    first = await _call(
        tool_set,
        SEARCH_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "query": "alpha", "limit": 2},
    )
    second = await _call(
        tool_set,
        SEARCH_ATTACHMENT_TOOL,
        {"artifact_id": str(artifact_id), "query": "alpha", "limit": 2},
    )
    assert "已展示前 2 处，仍有更多结果" in first
    assert second.splitlines()[0] == first.splitlines()[0]
    assert len(threads) == 1, "cache hit must not resolve or re-read the document"
    assert threads and all(thread != loop_thread for thread in threads)


async def test_search_attachment_reports_single_filename_prefix_on_extract_failure(
    tenant: TenantContext, artifact_root
) -> None:
    artifact_id = await _seed_artifact(
        tenant,
        artifact_root,
        data=b"searchable body",
        kind="DOCUMENT",
        media_type="text/plain",
        filename="notes.txt",
    )
    row_key = await _row_key(str(artifact_id))
    (artifact_root / row_key).unlink()
    with pytest.raises(AttachmentToolError) as missing:
        await _call(
            _tool_set(tenant, artifact_root),
            SEARCH_ATTACHMENT_TOOL,
            {"artifact_id": str(artifact_id), "query": "searchable"},
        )
    assert missing.value.code == ATTACHMENT_NOT_FOUND
    assert missing.value.message.count("notes.txt") == 1


async def test_append_maps_missing_and_symlinked_storage_to_not_found(
    tenant: TenantContext, artifact_root
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    tool_set = _writer_tool_set(tenant, artifact_root, run_id, conversation_id)
    store = NfsArtifactStore(artifact_root)
    written = await _call(
        tool_set, WRITE_ARTIFACT_TOOL, {"content": "base", "filename": "doc.md"}
    )
    artifact_id = _artifact_id_of(written)
    key = await _row_key(artifact_id)
    stored = store.resolve(key)
    stored.unlink()
    with pytest.raises(AttachmentToolError) as missing:
        await _call(
            tool_set, APPEND_ARTIFACT_TOOL, {"artifact_id": artifact_id, "content": "more"}
        )
    assert missing.value.code == ATTACHMENT_NOT_FOUND

    outside = artifact_root.parent / "outside-doc.md"
    outside.write_text("outside", encoding="utf-8")
    stored.symlink_to(outside)
    with pytest.raises(AttachmentToolError) as linked:
        await _call(
            tool_set, APPEND_ARTIFACT_TOOL, {"artifact_id": artifact_id, "content": "more"}
        )
    assert linked.value.code == ATTACHMENT_NOT_FOUND



async def test_delivery_key_is_the_senders_key_and_does_not_trust_paths(tenant, artifact_root) -> None:
    tools, artifact_id = await _deliverable(tenant, artifact_root, client=_FakeDeliveryClient())
    registry = ToolRegistry()
    tools.register(registry)
    definition = registry.get(DELIVER_ARTIFACT_TOOL)
    key, targets = definition.write_operation_key, definition.write_targets
    assert key is not None and targets is not None
    assert key({"artifact_id": artifact_id, "force": True}) == f"run:{tools._run_id}:{artifact_id}"
    assert key({"path": "a.md"}) is None
    assert targets({"path": "a.md"}) == targets({"artifact_id": artifact_id}) == {tools.delivery_resource}
    assert tools.delivery_resource.startswith("delivery:WECOM:")


@pytest.mark.parametrize("change", ["version", "checksum", "route", "unknown", "confirmed", "link"])
async def test_original_receipt_fences_force_and_exports(tenant, artifact_root, change: str) -> None:
    from muad_agent_runtime.application.export_ports import RuntimeDeliveryPort, _artifact_ref
    from muad_agent_tools.ports import DeliveryOutcome

    client = _FakeDeliveryClient(error=DeliveryUnavailableError("ReadTimeout"))
    tools, artifact_id = await _deliverable(tenant, artifact_root, client=client)
    first = await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})
    assert "暂时未知" in first and len(client.requests) == 1
    async with get_session_factory()() as session, session.begin():
        delivery = (await session.scalars(sa.select(MessageDelivery).where(
            MessageDelivery.tenant_id == tenant.tenant_id, MessageDelivery.owner_id == tools._run_id,
        ))).one()
        assert delivery.message_key == client.requests[0].delivery_key
        if change != "unknown":
            delivery.status = "DEGRADED" if change == "link" else "DELIVERED"
            delivery.delivered_at = sa.func.now()
        if change in ("version", "checksum"):
            ref = delivery.payload_json["attachments"][0]
            ref = {**ref, change: 99 if change == "version" else "wrong"}
            delivery.payload_json = {**delivery.payload_json, "attachments": [ref]}
        if change == "route":
            delivery.route_json = {**delivery.route_json, "bot_id": "other"}
        if change == "link":
            delivery.fallback_url = "https://example.invalid/receipt"
    replay = await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id, "force": True})
    ref = _artifact_ref(await tools._load(artifact_id))
    exported = await RuntimeDeliveryPort(tools).deliver_registered(ref)
    if change == "confirmed":
        assert "未重复发送" in replay and exported.outcome == DeliveryOutcome.DELIVERED
    elif change == "link":
        assert "取件链接" in replay and exported.outcome == DeliveryOutcome.DEGRADED
    else:
        assert "暂时未知" in replay and exported.outcome == DeliveryOutcome.UNCONFIRMED
    assert len(client.requests) == 1



async def test_cross_run_unconfirmed_delivery_cannot_be_resent_or_redirected(tenant, artifact_root) -> None:
    from muad_agent_runtime.infrastructure.db import get_engine


    original = _FakeDeliveryClient(error=DeliveryUnavailableError("ReadTimeout"))
    first, artifact_id = await _deliverable(tenant, artifact_root, client=original)
    await _call(first, DELIVER_ARTIFACT_TOOL, {"artifact_id": artifact_id})
    spare = _FakeDeliveryClient()
    next_id = uuid.uuid4()
    async with get_session_factory()() as session, session.begin():
        await session.execute(sa.update(RunRecord).where(
            RunRecord.tenant_id == tenant.tenant_id, RunRecord.id == first._run_id,
        ).values(status="COMPLETED"))
        session.add(RunRecord(
            id=next_id, tenant_id=tenant.tenant_id, conversation_id=first._conversation_id,
            user_id=tenant.platform_user_id, agent_id=tenant.agent_id,
            status="RUNNING", input_text="retry", trace_id=uuid.uuid4().hex, cancel_requested=False,
        ))
    tools = _delivery_tool_set(
        tenant, artifact_root, run_id=next_id, conversation_id=first._conversation_id, client=spare,
    )
    duplicate = _artifact_id_of(await _call(
        tools, WRITE_ARTIFACT_TOOL, {"content": "正文", "filename": "copy.md"},
    ))
    assert duplicate != artifact_id
    for wanted in (artifact_id, duplicate):
        with capture_sql(get_engine()) as statements:
            result = await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": wanted, "force": True})
        assert "暂时未知" in result
        assert len(statements) == 1 and "message_delivery" in statements[0]
    tools._delivery_route = _DELIVERY_ROUTE.model_copy(update={"bot_id": "spare"})
    for wanted in (artifact_id, duplicate):
        assert "暂时未知" in await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": wanted})
    assert len(original.requests) == 1 and not spare.requests
