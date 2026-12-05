"""Gateway renders human-input correction/closed envelopes under the triggering message."""

from __future__ import annotations

from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_im_gateway.channels.fake import FakeChannelAdapter

from tests.gateway.test_inbound import _pipeline, _sent_texts


def _invalid_data(*, multi: bool = False, allow_custom: bool = False) -> dict:
    return {
        "interrupt_id": "interrupt-1",
        "question": "选择客户",
        "options": [
            {"number": 1, "label": "客户一"},
            {"number": 2, "label": "客户二"},
            {"number": 3, "label": "建长任务"},
        ],
        "allow_custom": allow_custom,
        "multi_select": multi,
        "expires_at": "2026-12-04T10:10:00+00:00",
    }


async def _reply(error: AppError, catalog: MessageCatalog) -> str:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = error
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    await pipeline.handle(adapter, make_envelope())
    texts = _sent_texts(adapter)
    assert len(texts) == 1
    return texts[0]


async def test_invalid_text_lists_numbers_labels_and_instructions(
    catalog: MessageCatalog,
) -> None:
    text = await _reply(
        AppError(ErrorCode.HUMAN_INPUT_INVALID, data=_invalid_data()), catalog
    )

    assert "我还在等你回答：选择客户" in text
    assert "1. 客户一" in text
    assert "3. 建长任务" in text
    assert "回复编号或选项内容；也可以直接说你的答案" in text
    assert "/stop" in text
    assert "interrupt-1" not in text


async def test_multi_footer_mentions_numbers_and_natural_choice(catalog: MessageCatalog) -> None:
    text = await _reply(
        AppError(
            ErrorCode.HUMAN_INPUT_INVALID,
            data=_invalid_data(multi=True, allow_custom=True),
        ),
        catalog,
    )

    assert "1,3" in text
    assert "也可以直接说你的选择" in text
    assert "/stop" in text


async def test_free_text_correction_does_not_invent_options(catalog: MessageCatalog) -> None:
    data = {
        "interrupt_id": "interrupt-2",
        "question": "请描述问题",
        "options": [],
        "allow_custom": True,
        "multi_select": False,
    }
    text = await _reply(AppError(ErrorCode.HUMAN_INPUT_INVALID, data=data), catalog)

    assert "直接发送你的回答" in text
    assert "选 <编号>" not in text


async def test_closed_answer_names_the_reason(catalog: MessageCatalog) -> None:
    text = await _reply(
        AppError(
            ErrorCode.HUMAN_INPUT_CLOSED,
            data={"reason": "EXPIRED", "question": "选择客户"},
        ),
        catalog,
    )

    assert "这个问题已经结束" in text
    assert "已过期" in text
    assert "选择客户" not in text
