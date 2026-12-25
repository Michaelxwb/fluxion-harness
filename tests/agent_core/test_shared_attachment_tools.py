"""Shared attachment tools: extraction parity, cursors, lazy parsers and bounded isolation."""

from __future__ import annotations

import asyncio
import io
import threading
import time
import zipfile

import pytest
from muad_agent_core.tools import ToolCall, ToolError
from muad_agent_tools.shared import attachments
from muad_agent_tools.shared.attachments import (
    MAX_DOCUMENT_PARSE_WORKERS,
    MAX_TEXT_CHARS,
    AttachmentExtractor,
    AttachmentReadTools,
    ResolvedAttachment,
    document_parse_executor,
    extract_document,
    slice_text,
)


def _call(name: str = "read_attachment") -> ToolCall:
    return ToolCall(call_id="c1", name=name)


def _docx_bytes(text: str) -> bytes:
    import docx

    document = docx.Document()
    document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _resolver(items: dict[str, ResolvedAttachment]):
    async def resolve(
        artifact_id: str, offset: int, limit: int, cursor: object
    ) -> ResolvedAttachment:
        if artifact_id not in items:
            raise ToolError("ATTACHMENT_NOT_FOUND", "附件不存在或不可访问")
        return items[artifact_id]

    return resolve


async def test_shared_document_extraction_and_errors_match_between_hosts() -> None:
    docx = _docx_bytes("hello from docx")
    zipped = _zip_bytes({"notes.md": b"line one"})
    payloads = {
        "docx": (docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "pdf-bad": (b"%PDF-broken", "application/pdf"),
        "zip": (zipped, "application/zip"),
        "text": (b"plain text", "text/plain"),
        "binary": (b"\x00\x01", "application/octet-stream"),
    }
    outputs: list[tuple[str, str]] = []
    for host in ("runtime", "worker"):
        items = {
            f"{host}-{key}": ResolvedAttachment(
                f"{host}-{key}", media, f"{key}.dat", data
            )
            for key, (data, media) in payloads.items()
        }
        tools = AttachmentReadTools(_resolver(items))
        extracted = await tools.read_attachment(
            {"artifact_id": f"{host}-docx"}, call=_call()
        )
        assert "hello from docx" in extracted.content
        zipped_out = await tools.read_attachment(
            {"artifact_id": f"{host}-zip"}, call=_call()
        )
        assert "line one" in zipped_out.content
        with pytest.raises(ToolError) as broken:
            await tools.read_attachment({"artifact_id": f"{host}-pdf-bad"}, call=_call())
        assert broken.value.code == "ATTACHMENT_EXTRACT_FAILED"
        with pytest.raises(ToolError) as unsupported:
            await tools.read_attachment({"artifact_id": f"{host}-binary"}, call=_call())
        assert unsupported.value.code == "ATTACHMENT_TYPE_UNSUPPORTED"
        outputs.append((extracted.content, zipped_out.content))
    assert outputs[0] == outputs[1]


async def test_shared_tools_unify_image_guidance_view_receipt_and_windows() -> None:
    items = {
        "image": ResolvedAttachment("image", "image/png", "pic.png", b"png", kind="IMAGE"),
        "doc": ResolvedAttachment(
            "doc", "text/plain", "doc.txt", b"0123456789", kind="DOCUMENT"
        ),
        "empty-doc": ResolvedAttachment(
            "empty-doc",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "empty.docx",
            _docx_bytes("abc"),
            kind="DOCUMENT",
        ),
    }
    tools = AttachmentReadTools(_resolver(items))
    guidance = await tools.read_attachment({"artifact_id": "image"}, call=_call())
    assert "view_image" in guidance.content

    viewed = await tools.view_image({"artifact_id": "image"}, call=_call())
    assert "pic.png" in viewed.content
    assert "重看附件" in str(viewed.follow_ups[0].content[0])

    first = await tools.read_attachment(
        {"artifact_id": "empty-doc", "limit": 1},
        call=_call(),
    )
    assert "片段 0–1 / 共 3 字符" in first.content
    second = await tools.read_attachment(
        {"artifact_id": "empty-doc", "offset": 1, "limit": 2},
        call=_call(),
    )
    assert "片段 1–3 / 共 3 字符" in second.content
    beyond = await tools.read_attachment(
        {"artifact_id": "empty-doc", "offset": 3, "limit": 2},
        call=_call(),
    )
    assert "已到末尾" in beyond.content

    with pytest.raises(ToolError) as bad_limit:
        await tools.read_attachment(
            {"artifact_id": "empty-doc", "limit": MAX_TEXT_CHARS + 1}, call=_call()
        )
    assert bad_limit.value.code == "ATTACHMENT_LIMIT_INVALID"


def test_slice_text_and_parser_constraints() -> None:
    assert slice_text("abcdef", 2, 3) == "cde"
    assert slice_text("abcdef", 99, 3) == ""
    with pytest.raises(ToolError) as too_long:
        slice_text("x", 0, MAX_TEXT_CHARS + 1)
    assert too_long.value.code == "ATTACHMENT_LIMIT_INVALID"
    assert extract_document(b"plain", "text/plain") == "plain"


def test_document_parse_executor_is_dedicated_and_bounded() -> None:
    executor = document_parse_executor()
    assert executor is document_parse_executor()
    assert getattr(executor, "_max_workers", None) == MAX_DOCUMENT_PARSE_WORKERS


async def test_document_parsing_is_bounded_and_uses_dedicated_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = threading.Lock()
    active = 0
    peak = 0
    names: list[str] = []

    def fake_extract(data: bytes, media_type: str) -> str:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            names.append(threading.current_thread().name)
        time.sleep(0.05)
        with lock:
            active -= 1
        return data.decode()

    monkeypatch.setattr(attachments, "extract_document", fake_extract)
    extractor = AttachmentExtractor()
    results = await asyncio.gather(
        *(
            extractor.extract(f"id-{index}", b"ok", "application/pdf")
            for index in range(MAX_DOCUMENT_PARSE_WORKERS * 2)
        )
    )
    assert results == ["ok"] * (MAX_DOCUMENT_PARSE_WORKERS * 2)
    assert peak <= MAX_DOCUMENT_PARSE_WORKERS
    assert names and all(name.startswith("muad-doc-parse") for name in names)


async def test_cancelled_parse_does_not_cache_or_return_late_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    events: list[tuple[str, float, float]] = []

    def slow(data: bytes, media_type: str) -> str:
        started.set()
        release.wait(2.0)
        return "late"

    monkeypatch.setattr(attachments, "extract_document", slow)
    extractor = AttachmentExtractor(observer=lambda *event: events.append(event))
    task = asyncio.create_task(extractor.extract("late-id", b"x", "application/pdf"))
    try:
        await asyncio.to_thread(started.wait, 1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    await asyncio.sleep(0.05)
    assert extractor.cached("late-id") is None
    assert [event for event, _, _ in events if event != "STUCK"] == [
        "STARTED", "READ", "CANCELLED"
    ]
    assert [count for event, count, _ in events if event == "STUCK"] == [1, 0]


async def test_document_loader_is_lazy_and_cache_hit_avoids_second_read() -> None:
    reads = 0

    async def load_doc() -> bytes:
        nonlocal reads
        reads += 1
        return _docx_bytes("cached docx")

    async def resolver(artifact_id, offset, limit, cursor):
        return ResolvedAttachment(
            artifact_id,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "doc.docx",
            b"",
            load_data=load_doc,
        )

    tools = AttachmentReadTools(resolver)
    first = await tools.read_attachment({"artifact_id": "doc"}, call=_call())
    second = await tools.read_attachment({"artifact_id": "doc"}, call=_call())
    assert "cached docx" in first.content and second.content == first.content
    assert reads == 1, "cache hit must not reload document bytes"


async def test_image_guidance_never_loads_bytes_and_view_image_loads_explicitly() -> None:
    calls = 0

    async def load_image() -> bytes:
        nonlocal calls
        calls += 1
        return b"png-bytes"

    async def resolver(artifact_id, offset, limit, cursor):
        return ResolvedAttachment(
            "image", "image/png", "pic.png", b"", kind="IMAGE", load_data=load_image
        )

    tools = AttachmentReadTools(resolver)
    guidance = await tools.read_attachment({"artifact_id": "image"}, call=_call())
    assert "view_image" in guidance.content
    assert calls == 0
    viewed = await tools.view_image({"artifact_id": "image"}, call=_call())
    assert calls == 1
    assert "pic.png" in viewed.content
    assert viewed.follow_ups


async def test_cancelled_queued_parses_do_not_consume_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    started = threading.Event()
    lock = threading.Lock()
    calls = 0

    def slow(data: bytes, media_type: str) -> str:
        nonlocal calls
        with lock:
            calls += 1
        started.set()
        release.wait(2.0)
        return "parsed"

    monkeypatch.setattr(attachments, "extract_document", slow)
    extractor = AttachmentExtractor()
    tasks = [
        asyncio.create_task(extractor.extract(f"id-{index}", b"x", "application/pdf"))
        for index in range(MAX_DOCUMENT_PARSE_WORKERS + 2)
    ]
    try:
        await asyncio.sleep(0.05)
        assert started.is_set()
        for task in tasks[MAX_DOCUMENT_PARSE_WORKERS:]:
            task.cancel()
        for task in tasks[MAX_DOCUMENT_PARSE_WORKERS:]:
            with pytest.raises(asyncio.CancelledError):
                await task
        release.set()
        results = await asyncio.gather(*tasks[:MAX_DOCUMENT_PARSE_WORKERS])
        assert results == ["parsed"] * MAX_DOCUMENT_PARSE_WORKERS
        assert calls == MAX_DOCUMENT_PARSE_WORKERS, "cancelled queued parses must not run"
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_view_image_rejects_non_image_and_loader_errors_keep_single_filename_prefix() -> None:
    async def failing_loader() -> bytes:
        raise attachments.AttachmentToolError("ATTACHMENT_NOT_FOUND", "附件内容不可读")

    items = {
        "text": ResolvedAttachment("text", "text/plain", "a.txt", b"hello", kind="DOCUMENT"),
        "doc": ResolvedAttachment(
            "doc",
            "application/pdf",
            "doc.pdf",
            b"",
            kind="DOCUMENT",
            load_data=failing_loader,
        ),
        "anon": ResolvedAttachment("anon", "text/plain", "", b"hello", kind="DOCUMENT"),
    }
    tools = AttachmentReadTools(_resolver(items))
    with pytest.raises(ToolError) as unsupported:
        await tools.view_image({"artifact_id": "text"}, call=_call("view_image"))
    assert unsupported.value.code == "ATTACHMENT_TYPE_UNSUPPORTED"
    with pytest.raises(ToolError) as missing:
        await tools.read_attachment({"artifact_id": "doc"}, call=_call())
    assert missing.value.code == "ATTACHMENT_NOT_FOUND"
    assert missing.value.message.count("doc.pdf") == 1
    anonymous = await tools.read_attachment({"artifact_id": "anon"}, call=_call())
    assert "(未命名)" in anonymous.content
    assert "(未命名)：" not in anonymous.content


async def test_document_parse_timeout_fails_fast_when_pool_exhausted_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    started = 0
    lock = threading.Lock()

    def fake_extract(data: bytes, media_type: str) -> str:
        nonlocal started
        if data == b"hang":
            with lock:
                started += 1
            release.wait(2.0)
            return "late"
        return "ok"

    monkeypatch.setattr(attachments, "extract_document", fake_extract)
    monkeypatch.setattr(attachments, "MAX_DOCUMENT_PARSE_SECONDS", 0.05)
    executor = attachments.document_parse_executor()
    extractor = AttachmentExtractor()
    tasks = [
        asyncio.create_task(extractor.extract(f"hang-{index}", b"hang", "application/pdf"))
        for index in range(MAX_DOCUMENT_PARSE_WORKERS)
    ]
    try:
        for _ in range(100):
            with lock:
                if started >= MAX_DOCUMENT_PARSE_WORKERS:
                    break
            await asyncio.sleep(0.01)
        for task in tasks:
            with pytest.raises(ToolError) as timed_out:
                await task
            assert timed_out.value.code == "ATTACHMENT_EXTRACT_FAILED"
            assert "超时" in timed_out.value.message
        fast_started = time.monotonic()
        with pytest.raises(ToolError) as exhausted:
            await extractor.extract("fresh", b"ok", "application/pdf")
        assert exhausted.value.code == "ATTACHMENT_EXTRACT_FAILED"
        assert "线程池暂不可用" in exhausted.value.message
        assert time.monotonic() - fast_started < 0.2
        assert attachments.document_parse_executor() is executor
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    for _ in range(100):
        if attachments._parse_stuck_count() == 0:  # noqa: SLF001
            break
        await asyncio.sleep(0.01)
    assert attachments._parse_stuck_count() == 0  # noqa: SLF001
    result = await asyncio.wait_for(
        extractor.extract("fresh", b"ok", "application/pdf"), timeout=1.0
    )
    assert result == "ok"


async def test_document_parse_timeout_does_not_cancel_queued_sibling_or_retire_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    started = 0
    lock = threading.Lock()

    def fake_extract(data: bytes, media_type: str) -> str:
        nonlocal started
        if data == b"hang":
            with lock:
                started += 1
            release.wait(2.0)
            return "late"
        return "queued-ok"

    monkeypatch.setattr(attachments, "extract_document", fake_extract)
    monkeypatch.setattr(attachments, "MAX_DOCUMENT_PARSE_SECONDS", 0.2)
    extractor = AttachmentExtractor()
    executor = attachments.document_parse_executor()
    hangs = [
        asyncio.create_task(extractor.extract(f"hang-{index}", b"hang", "application/pdf"))
        for index in range(MAX_DOCUMENT_PARSE_WORKERS)
    ]
    queued: asyncio.Task[str] | None = None
    try:
        for _ in range(100):
            with lock:
                if started >= MAX_DOCUMENT_PARSE_WORKERS:
                    break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        queued = asyncio.create_task(
            extractor.extract("queued", b"ok", "application/pdf")
        )
        for task in hangs:
            with pytest.raises(ToolError):
                await task
        assert not queued.done(), "queued sibling must survive other parse timeouts"
        release.set()
        result = await asyncio.wait_for(queued, timeout=1.0)
        assert result == "queued-ok"
        assert attachments.document_parse_executor() is executor
    finally:
        release.set()
        await asyncio.gather(*hangs, return_exceptions=True)
        if queued is not None:
            await asyncio.gather(queued, return_exceptions=True)
        for _ in range(100):
            if attachments._parse_stuck_count() == 0:  # noqa: SLF001
                break
            await asyncio.sleep(0.01)


async def test_document_queue_cancellation_skips_read_and_failure_returns_slot() -> None:
    gate = asyncio.Event()
    reads = 0

    async def load() -> bytes:
        nonlocal reads
        reads += 1
        await gate.wait()
        raise OSError("read failed")

    tasks = [
        asyncio.create_task(AttachmentExtractor().extract(str(i), load, "application/pdf"))
        for i in range(MAX_DOCUMENT_PARSE_WORKERS + 1)
    ]
    await asyncio.sleep(0)
    tasks[-1].cancel()
    gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert reads == MAX_DOCUMENT_PARSE_WORKERS
    assert isinstance(results[-1], asyncio.CancelledError)
    assert all(isinstance(error, OSError) for error in results[:-1])
    assert attachments._available == MAX_DOCUMENT_PARSE_WORKERS
