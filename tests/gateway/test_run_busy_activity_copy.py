"""IM new-message RUN_BUSY uses the activity copy, never the generic API message."""

from __future__ import annotations

from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_im_gateway.channels.fake import FakeChannelAdapter

from tests.gateway.test_inbound import _pipeline, _sent_texts

RUN_BUSY_COPY = (
    "上一条还在处理，这条暂未处理。稍后回复可能和新问题无关；可稍后重发，或发 /stop 停止。"
)


async def test_im_run_busy_uses_the_unhandled_new_message_copy(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(ErrorCode.RUN_BUSY)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _sent_texts(adapter) == [RUN_BUSY_COPY]
    assert _sent_texts(adapter) != [catalog.message(str(ErrorCode.RUN_BUSY), "zh-CN")]


async def test_other_dependency_errors_keep_the_generic_catalog_copy(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(ErrorCode.MODEL_UNAVAILABLE)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _sent_texts(adapter) == [catalog.message(str(ErrorCode.MODEL_UNAVAILABLE), "zh-CN")]
