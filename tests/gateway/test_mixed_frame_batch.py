"""Single-frame media batches preserve the instruction and attachment count across ingress."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from muad_artifact_store import NfsArtifactStore
from muad_contracts import AttachmentFailure, InboundEvent
from muad_im_connector.platform_settings import ConnectorBatchSettings, default_batch_settings
from muad_im_connector.runtime import _media_envelope
from muad_im_core.inbound_batch import BatchSettings, InboundBatchCoordinator
from muad_im_gateway.application.attachment_gate import MAX_ATTACHMENTS_PER_MESSAGE
from muad_im_gateway.application.inbound_attachments import InboundAttachmentStore
from muad_im_gateway.application.inbound_streams import _envelope
from muad_im_gateway.channels.fake import FakeBlob, FakeChannelAdapter

from tests.gateway.test_inbound_attachment_flow import _build_pipeline, _fake_outbound, _NullDedupe
from tests.gateway.test_progress_settings import FakePlatformSettingsClient, _snapshot
from tests.im_connector.test_runtime_inbound import _message, _runtime
from tests.im_connector.test_runtime_media import _media
from tests.im_core.test_inbound_batch import MemoryJournal, Publisher, _event, _frame, _lease, _ref

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("count", "accepted", "code"), [
    (6, 0, "ATTACHMENT_COUNT_EXCEEDED"),
    (1_000_000, 0, "ATTACHMENT_COUNT_EXCEEDED"),
    (1, 0, "ATTACHMENT_TOO_LARGE"),
    (2, 1, "ATTACHMENT_TYPE_NOT_ALLOWED"),
    (3, 0, "ATTACHMENT_FETCH_TIMEOUT"),
    (4, 0, "ATTACHMENT_FETCH_FAILED"),
])
async def test_mixed_instruction_is_not_run_with_missing_files(
    tmp_path: Path, count: int, accepted: int, code: str,
) -> None:
    publisher = Publisher()
    batches = InboundBatchCoordinator(lease=_lease, journal=MemoryJournal(), publish=publisher)
    frame = replace(_frame("files", text="解析附件", media=True), media_count=count)
    if await batches.register(frame, BatchSettings(300, 5000, 5)):
        if code == "ATTACHMENT_FETCH_TIMEOUT":
            await batches.fail(frame, code)
        elif code != "ATTACHMENT_FETCH_FAILED":  # Leave this frame pending until shutdown.
            await batches.complete(_event("files", attachments=(_ref("ok.txt"),) * accepted).model_copy(
                update={"attachment_failures": (AttachmentFailure(key=f"files#{accepted}", code=code),)},
            ))
    await batches.flush_all()
    ((event, members),) = publisher.events
    assert members == ("files",)
    assert len(event.attachment_failures) == 1
    assert event.text == frame.text
    pipeline, console, runtime = _build_pipeline(tmp_path, _NullDedupe())
    adapter = FakeChannelAdapter()
    restored = InboundEvent.model_validate_json(event.model_dump_json())
    await pipeline.handle(adapter, _envelope(restored, adapter))
    assert not runtime.run_requests
    (audit,) = console.audit_calls
    assert (audit.outcome, audit.reason_code) == ("FAILED", code)
    assert (audit.attachment_count, audit.accepted_count) == (count, accepted)
    (receipt,) = _fake_outbound(adapter)
    assert "未处理" in receipt


@pytest.mark.parametrize(("caption", "accepted"), [("", 4), ("解析附件", 5)])
async def test_captionless_multi_file_batch_also_requires_every_attachment(
    tmp_path: Path, caption: str, accepted: int,
) -> None:
    publisher = Publisher()
    batches = InboundBatchCoordinator(lease=_lease, journal=MemoryJournal(), publish=publisher)
    frame = replace(_frame("files", text=caption, media=True), media_count=5)
    assert await batches.register(frame, BatchSettings(300, 5000, 5))
    refs = tuple(_ref(f"{i}.txt") for i in range(accepted))
    event = _event("files", attachments=refs)
    if accepted < frame.media_count:
        failure = AttachmentFailure(key="files#4", code="ATTACHMENT_TYPE_NOT_ALLOWED")
        event = event.model_copy(update={"attachment_failures": (failure,)})
    await batches.complete(event)
    await batches.flush_all()
    ((merged, _),) = publisher.events
    pipeline, console, runtime = _build_pipeline(tmp_path, _NullDedupe())
    adapter = FakeChannelAdapter()
    await pipeline.handle(adapter, _envelope(merged, adapter))
    (audit,) = console.audit_calls
    assert (audit.attachment_count, audit.accepted_count) == (5, len(refs))
    if accepted < frame.media_count:
        assert not runtime.run_requests and "未处理" in _fake_outbound(adapter)[0]
    else:
        (request,) = runtime.run_requests
        assert request.message.text == caption
        assert tuple(request.message.attachments) == refs
        assert _fake_outbound(adapter)[0].startswith(f"已收到 {len(refs)} 个附件")


async def test_overflow_includes_pending_and_new_media_without_double_counting() -> None:
    publisher = Publisher()
    batches = InboundBatchCoordinator(lease=_lease, journal=MemoryJournal(), publish=publisher)
    settings = BatchSettings(300, 5000, 5)
    assert await batches.register(replace(_frame("first", media=True), media_count=2), settings)
    assert not await batches.register(replace(_frame("next", media=True), media_count=4), settings)
    await batches.flush_all()
    ((merged, members),) = publisher.events
    assert members == ("first", "next")
    assert merged.require_complete_attachments
    assert [(failure.code, failure.count) for failure in merged.attachment_failures] == [
        ("ATTACHMENT_FETCH_FAILED", 2), ("ATTACHMENT_COUNT_EXCEEDED", 4),
    ]


async def test_mixed_frame_missing_materialization_cannot_become_text_only() -> None:
    publisher = Publisher()
    batches = InboundBatchCoordinator(lease=_lease, journal=MemoryJournal(), publish=publisher)
    frame = _frame("mixed", text="解析附件", media=True)
    assert await batches.register(frame, BatchSettings(300, 5000, 5))
    await batches.complete(_event("mixed"))
    await batches.flush_all()
    ((merged, _),) = publisher.events
    assert merged.require_complete_attachments
    (failure,) = merged.attachment_failures
    assert failure.code == "ATTACHMENT_FETCH_FAILED"


@pytest.mark.parametrize(("limit", "updated_limit"), [(1, 2), (2, 6), (5, 5), (6, 2)])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("extra", [0, 1, 2])
async def test_configured_limit_is_identical_for_mixed_and_split_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int, updated_limit: int, mixed: bool, extra: int,
) -> None:
    connector, _, publisher = _runtime(batch_journal=MemoryJournal())
    coordinator = connector._batch_coordinator
    assert coordinator is not None
    adapter = FakeChannelAdapter()
    monkeypatch.setattr(connector, "_adapter", adapter)
    monkeypatch.setattr(connector, "_attachment_store", InboundAttachmentStore(NfsArtifactStore(tmp_path)))
    monkeypatch.setattr(coordinator, "_clock", lambda: 0.0)
    current = replace(default_batch_settings(), max_attachments=limit)

    async def settings() -> ConnectorBatchSettings:
        return current

    monkeypatch.setattr(connector, "_platform_values", settings)
    count = limit + extra
    if not mixed:
        await connector._publish_inbound(_message("text", "读取所有附件"))
        current = replace(current, max_attachments=updated_limit)
    for index in range(1 if mixed else count):
        mid = f"frame-{index}"
        frame = _media(mid)
        if mixed:
            frame = replace(frame, media=frame.media * count, message_type="mixed", text="读取所有附件")
        blobs = [FakeBlob(str(i).encode(), "text/plain", f"{i}.txt") for i in range(len(frame.media))]
        await adapter.push(_media_envelope(adapter.name, frame), blobs=blobs)
        await connector._publish_inbound(frame)
        if connector._media_tasks:
            await asyncio.gather(*connector._media_tasks.values())
    await coordinator.flush_all()
    event, = publisher.events
    pipeline, console, runtime = _build_pipeline(tmp_path, _NullDedupe())
    reply = _snapshot({"im": {"inbound_batch_max_attachments": updated_limit}})
    monkeypatch.setattr(pipeline, "_settings_client", FakePlatformSettingsClient([reply]))
    restored = InboundEvent.model_validate_json(event.model_dump_json())
    await pipeline.handle(adapter, _envelope(restored, adapter))
    audit, = console.audit_calls
    assert audit.attachment_count == count
    if extra:
        assert not runtime.run_requests and audit.reason_code == "ATTACHMENT_COUNT_EXCEEDED"
        receipt, = _fake_outbound(adapter)
        assert "未处理" in receipt and f"一次最多接收 {limit} 个附件" in receipt
    else:
        request, = runtime.run_requests
        assert audit.outcome == "RECEIVED" and len(request.message.attachments) == limit


@pytest.mark.parametrize("use_connector", [False, True])
async def test_direct_attachment_limit_uses_the_local_gate_not_batch_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_connector: bool,
) -> None:
    adapter = FakeChannelAdapter()
    limit = MAX_ATTACHMENTS_PER_MESSAGE
    frame = _media("direct")
    frame = replace(frame, media=frame.media * (limit + 1))
    envelope = _media_envelope(adapter.name, frame)
    blobs = [FakeBlob(str(i).encode(), "text/plain", f"{i}.txt") for i in range(len(frame.media))]
    await adapter.push(envelope, blobs=blobs)
    if use_connector:
        connector, _, publisher = _runtime()
        monkeypatch.setattr(connector, "_adapter", adapter)
        store = InboundAttachmentStore(NfsArtifactStore(tmp_path))
        monkeypatch.setattr(connector, "_attachment_store", store)
        await connector._publish_inbound(frame)
        event, = publisher.events
        envelope = _envelope(InboundEvent.model_validate_json(event.model_dump_json()), adapter)
    pipeline, console, runtime = _build_pipeline(tmp_path, _NullDedupe())
    reply = _snapshot({"im": {"inbound_batch_max_attachments": 2}})
    monkeypatch.setattr(pipeline, "_settings_client", FakePlatformSettingsClient([reply]))
    await pipeline.handle(adapter, envelope)
    request, = runtime.run_requests
    audit, = console.audit_calls
    assert len(request.message.attachments) == audit.accepted_count == limit
    assert audit.attachment_count == limit + 1 and audit.reason_code == "ATTACHMENT_COUNT_EXCEEDED"
    assert f"一次最多接收 {limit} 个附件" in _fake_outbound(adapter)[0]
