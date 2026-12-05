"""Deterministic text-answer parsing for normal human questions."""

from __future__ import annotations

import uuid

import pytest
from muad_agent_runtime.application.human_input_parser import (
    HumanInputInvalid,
    HumanOption,
    human_input_closed_data,
    human_input_invalid_data,
    options_of,
    parse_human_input,
)
from muad_agent_runtime.infrastructure.models.runtime import RunInterrupt

OPTIONS = options_of(
    [
        {"id": "c1", "name": "客户一"},
        {"id": "c2", "name": "客户二"},
        {"id": "c3", "name": "建长任务"},
    ]
)


def _parse(text: str, *, allow_custom: bool = False, multi: bool = False, ids: bool = False):
    return parse_human_input(
        text,
        OPTIONS,
        allow_custom=allow_custom,
        multi_select=multi,
        accept_option_ids=ids,
    )


@pytest.mark.parametrize("text", ["选 3", "选3", "第3个", "第 3 个", "3"])
def test_position_forms_map_to_persisted_order(text: str) -> None:
    parsed = _parse(text)
    assert [(item.number, item.id, item.label) for item in parsed.selections] == [
        (3, "c3", "建长任务")
    ]
    assert parsed.custom == ()


@pytest.mark.parametrize("text", ["客户二", " 客户二 "])
def test_unique_exact_label_is_accepted(text: str) -> None:
    parsed = _parse(text)
    assert parsed.selections[0].id == "c2"


@pytest.mark.parametrize("multi_select", [False, True])
def test_label_outer_whitespace_does_not_prevent_text_selection(multi_select: bool) -> None:
    option = HumanOption(number=1, id="c1", label=" 1.1 版本 ")
    parsed = parse_human_input(
        "1.1 版本", (option,), allow_custom=False, multi_select=multi_select,
    )
    assert parsed.selections == (option,)


def test_out_of_range_and_unknown_text_are_rejected() -> None:
    with pytest.raises(HumanInputInvalid) as out:
        _parse("4")
    assert out.value.reason == "OUT_OF_RANGE"
    with pytest.raises(HumanInputInvalid):
        _parse("客户四")
    with pytest.raises(HumanInputInvalid):
        _parse("")


def test_custom_requires_allow_custom_and_answer_prefix() -> None:
    parsed = _parse("答 3", allow_custom=True)
    assert parsed.selections == ()
    assert parsed.custom == ("3",)
    with pytest.raises(HumanInputInvalid):
        _parse("答 3")
    parsed = _parse("客户四", allow_custom=True)
    assert parsed.custom == ("客户四",)


@pytest.mark.parametrize("text", ["select 2", "Select 2", "choose 2"])
def test_english_select_alias_maps_to_persisted_order(text: str) -> None:
    parsed = _parse(text)
    assert parsed.selections[0].id == "c2"


def test_english_answer_alias_is_a_custom_answer() -> None:
    parsed = _parse("answer 3", allow_custom=True)
    assert parsed.selections == ()
    assert parsed.custom == ("3",)
    with pytest.raises(HumanInputInvalid):
        _parse("answer 3")
    # 英文前缀要求空白边界：普通单词不能被吃掉前缀。
    ordinary = _parse("answerable", allow_custom=True)
    assert ordinary.custom == ("answerable",)


def test_exact_label_wins_over_answer_prefix() -> None:
    """标签本身以 `Answer ...` 开头时必须命中标签，不能被当成自由输入。"""
    options = options_of(
        [
            {"id": "c1", "name": "Answer in English"},
            {"id": "c2", "name": "用中文回答"},
        ]
    )
    parsed = parse_human_input(
        "Answer in English", options, allow_custom=True, multi_select=False
    )
    assert [item.id for item in parsed.selections] == ["c1"]
    assert parsed.custom == ()

    multi = parse_human_input(
        "Answer in English\n用中文回答", options, allow_custom=True, multi_select=True
    )
    assert [item.id for item in multi.selections] == ["c1", "c2"]
    assert multi.custom == ()


def test_english_multi_select_and_custom_lines() -> None:
    parsed = _parse("select 1,3", multi=True)
    assert [item.number for item in parsed.selections] == [1, 3]
    mixed = _parse("select 1\nanswer 客户四", multi=True, allow_custom=True)
    assert [item.number for item in mixed.selections] == [1]
    assert mixed.custom == ("客户四",)


def test_text_channels_do_not_accept_raw_option_ids() -> None:
    with pytest.raises(HumanInputInvalid):
        _parse("c2")
    parsed = _parse("c2", ids=True)
    assert parsed.selections[0].id == "c2"


def test_free_text_without_options() -> None:
    parsed = parse_human_input(
        "今天先不处理", (), allow_custom=False, multi_select=False
    )
    assert parsed.free_text is True
    assert parsed.selections == ()


def test_multi_select_accepts_commas_and_newlines() -> None:
    for text in ("选 1,3", "选 1，3", "选 1\n3", "1\n3"):
        parsed = _parse(text, multi=True)
        assert [item.number for item in parsed.selections] == [1, 3]


def test_multi_select_custom_is_its_own_answer_line() -> None:
    parsed = _parse("选 1\n答 客户四", multi=True, allow_custom=True)
    assert [item.number for item in parsed.selections] == [1]
    assert parsed.custom == ("客户四",)
    with pytest.raises(HumanInputInvalid):
        _parse("选 1\n客户四", multi=True, allow_custom=True)


def test_webchat_multi_select_accepts_ids_and_combined_custom() -> None:
    parsed = _parse("c1\nc3", multi=True, ids=True)
    assert [item.id for item in parsed.selections] == ["c1", "c3"]

    combined = _parse("c1\nc3\n自带水杯", multi=True, allow_custom=True, ids=True)
    assert [item.id for item in combined.selections] == ["c1", "c3"]
    assert combined.custom == ("自带水杯",)

    custom_only = _parse("自带水杯", multi=True, allow_custom=True, ids=True)
    assert custom_only.selections == ()
    assert custom_only.custom == ("自带水杯",)


def test_text_multi_select_still_rejects_raw_ids() -> None:
    with pytest.raises(HumanInputInvalid):
        _parse("c1\nc3", multi=True)


def test_numeric_option_ids_do_not_change_display_positions() -> None:
    numeric = options_of(
        [
            {"id": "3", "name": "第一项"},
            {"id": "1", "name": "第二项"},
            {"id": "2", "name": "第三项"},
        ]
    )
    first = parse_human_input(
        "选 1",
        numeric,
        allow_custom=False,
        multi_select=False,
    )
    third = parse_human_input(
        "第3个",
        numeric,
        allow_custom=False,
        multi_select=False,
    )
    by_id = parse_human_input(
        "1",
        numeric,
        allow_custom=False,
        multi_select=False,
        accept_option_ids=True,
    )
    assert first.selections[0].label == "第一项"
    assert third.selections[0].label == "第三项"
    assert by_id.selections[0].label == "第二项"


@pytest.mark.parametrize("text", ["选 1,1", "", "选 4", "选 c1"])
def test_multi_select_rejects_duplicates_ranges_and_ids(text: str) -> None:
    with pytest.raises(HumanInputInvalid):
        _parse(text, multi=True)


def test_correction_payload_has_numbers_and_labels_but_no_option_ids() -> None:
    interrupt = RunInterrupt(
        id=uuid.uuid4(),
        tenant_id="t",
        run_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        interrupt_type="HUMAN_INPUT",
        prompt_text=(
            "选择客户\n\n1. 客户一\n2. 客户二\n\n回复「选 <编号>」。\n"
            "发「/stop」可结束本次操作，然后继续提问。"
        ),
        options_json=[{"id": "c1", "name": "客户一"}, {"id": "c2", "name": "客户二"}],
        proposal_json={"allow_custom": True, "multi_select": False, "question": "选择客户"},
        status="WAITING",
    )
    data = human_input_invalid_data(interrupt)
    assert data["question"] == "选择客户"
    assert data["options"] == [
        {"number": 1, "label": "客户一"},
        {"number": 2, "label": "客户二"},
    ]
    assert data["allow_custom"] is True
    assert "c1" not in str(data["options"])

    closed = human_input_closed_data(interrupt, "CANCELLED")
    assert closed == {
        "reason": "CANCELLED",
        "interrupt_id": str(interrupt.id),
        "question": "选择客户",
    }


def test_structured_answer_never_reinterprets_literal_custom_text() -> None:
    from muad_agent_runtime.application.human_input_parser import (
        StructuredHumanAnswer,
        parse_structured_answer,
    )

    numeric_custom = parse_structured_answer(
        StructuredHumanAnswer(custom_text="2"),
        OPTIONS,
        allow_custom=True,
        multi_select=False,
    )
    assert numeric_custom.selections == ()
    assert numeric_custom.custom == ("2",)

    answer_prefix = parse_structured_answer(
        StructuredHumanAnswer(custom_text="答复"),
        OPTIONS,
        allow_custom=True,
        multi_select=False,
    )
    assert answer_prefix.selections == ()
    assert answer_prefix.custom == ("答复",)

    multi_custom = parse_structured_answer(
        StructuredHumanAnswer(option_ids=("c1", "c3"), custom_text="华东,华南"),
        OPTIONS,
        allow_custom=True,
        multi_select=True,
    )
    assert [item.id for item in multi_custom.selections] == ["c1", "c3"]
    assert multi_custom.custom == ("华东,华南",)

    by_id = parse_structured_answer(
        StructuredHumanAnswer(option_ids=("c2",)),
        OPTIONS,
        allow_custom=False,
        multi_select=False,
    )
    assert [item.id for item in by_id.selections] == ["c2"]


def test_structured_answer_rejects_unknown_duplicate_and_invalid_combinations() -> None:
    from muad_agent_runtime.application.human_input_parser import (
        StructuredHumanAnswer,
        parse_structured_answer,
    )

    with pytest.raises(HumanInputInvalid):
        parse_structured_answer(
            StructuredHumanAnswer(option_ids=("missing",)),
            OPTIONS,
            allow_custom=False,
            multi_select=False,
        )
    with pytest.raises(HumanInputInvalid):
        parse_structured_answer(
            StructuredHumanAnswer(option_ids=("c1", "c1")),
            OPTIONS,
            allow_custom=False,
            multi_select=True,
        )
    with pytest.raises(HumanInputInvalid):
        parse_structured_answer(
            StructuredHumanAnswer(custom_text="自定义"),
            OPTIONS,
            allow_custom=False,
            multi_select=False,
        )
    with pytest.raises(HumanInputInvalid):
        parse_structured_answer(
            StructuredHumanAnswer(option_ids=("c1",), custom_text="自定义"),
            OPTIONS,
            allow_custom=True,
            multi_select=False,
        )
