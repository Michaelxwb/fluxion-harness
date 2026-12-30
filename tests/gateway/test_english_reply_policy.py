"""English tenant replies with Chinese input and no request to switch languages."""

import re

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_contracts.channel import AttachmentFailure
from muad_im_gateway.channels.fake import FakeChannelAdapter
from test_inbound import _LocaleSettingsClient, _pipeline, _sent_texts


@pytest.fixture
def english_gateway(catalog: MessageCatalog):
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    pipeline = _pipeline(
        console, runtime, catalog=catalog, settings_client=_LocaleSettingsClient("en-US")
    )
    return pipeline, runtime, FakeChannelAdapter()


def assert_english_feedback(texts: list[str]) -> None:
    assert texts
    for text in texts:
        assert re.search(r"[a-zA-Z]{2,}", text), text
        assert not re.search(r"[\u3400-\u9fff]", text), text
        assert not re.search(r"\{\w+\}", text), text


@pytest.mark.parametrize("code", [
    "ATTACHMENT_TYPE_NOT_ALLOWED", "ATTACHMENT_TOO_LARGE",
    "ATTACHMENT_COUNT_EXCEEDED", "ATTACHMENT_FETCH_FAILED",
])
@pytest.mark.parametrize("whole_batch", [False, True])
async def test_attachment_rejection_in_english(english_gateway, code, whole_batch):
    pipeline, _, adapter = english_gateway
    envelope = make_envelope(text="").model_copy(update={
        "attachment_failures": [AttachmentFailure(key="file#0", code=code)],
        "require_complete_attachments": whole_batch,
    })
    await pipeline.handle(adapter, envelope)
    assert_english_feedback(_sent_texts(adapter))


async def test_unsupported_media_in_english(english_gateway):
    pipeline, _, adapter = english_gateway
    envelope = make_envelope(text="").model_copy(update={"unsupported_media": "OTHER"})
    await pipeline.handle(adapter, envelope)
    assert_english_feedback(_sent_texts(adapter))


async def test_upstream_chinese_error_in_english(english_gateway):
    pipeline, runtime, adapter = english_gateway
    runtime.run_error = AppError(
        ErrorCode.ATTACHMENT_COUNT_EXCEEDED, rendered_message="一次最多接收 5 个附件"
    )
    await pipeline.handle(adapter, make_envelope(text="检查设备"))
    assert_english_feedback(_sent_texts(adapter))


async def test_overload_in_english(english_gateway):
    pipeline, _, adapter = english_gateway
    await pipeline._refuse_overloaded(adapter, make_envelope(text="检查设备"))
    assert_english_feedback(_sent_texts(adapter))


@pytest.mark.parametrize(
    "locale, expected", [("en-US", "Request validation failed"), ("zh-CN", "请求参数校验失败")]
)
async def test_upstream_validation_receipt(catalog, locale, expected):
    from muad_api.response import nested_or_top_error_code
    from muad_im_gateway.application.envelope import rendered_message_from_payload

    payload = {"code": "COMMON_VALIDATION_ERROR", "msg": "请求参数校验失败", "data": {"errors": []}}
    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    console.resolve_response = resolved_response()
    runtime.run_error = AppError(
        nested_or_top_error_code(payload), rendered_message=rendered_message_from_payload(payload)
    )
    pipeline = _pipeline(console, runtime, catalog=catalog, settings_client=_LocaleSettingsClient(locale))
    adapter = FakeChannelAdapter()
    await pipeline.handle(adapter, make_envelope())
    assert _sent_texts(adapter) == [expected]


@pytest.mark.parametrize("limit", [5, 17])
async def test_legacy_count_limit_is_preserved(english_gateway, limit):
    pipeline, runtime, adapter = english_gateway
    runtime.run_error = AppError(
        ErrorCode.ATTACHMENT_COUNT_EXCEEDED, rendered_message=f"一次最多接收 {limit} 个附件"
    )
    await pipeline.handle(adapter, make_envelope())
    assert _sent_texts(adapter) == [
        f"At most {limit} attachments are accepted per batch. "
        "Please resend in smaller batches; nothing was processed."
    ]


@pytest.mark.parametrize("batch", [True, False])
async def test_real_media_type_is_preserved(english_gateway, batch):
    pipeline, _, adapter = english_gateway
    failure = AttachmentFailure(key="file#0", code="ATTACHMENT_TYPE_NOT_ALLOWED", media_type="video/mp4")
    envelope = make_envelope(text="").model_copy(update={
        "attachment_failures": [failure], "require_complete_attachments": batch,
    })
    await pipeline.handle(adapter, envelope)
    assert "Unsupported attachment type (video/mp4)." in _sent_texts(adapter)[0]
