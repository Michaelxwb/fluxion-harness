"""Reply-language policy: memory preference > platform default, resolved once."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from muad_agent_core.memory.components import MemoryComponent
from muad_agent_core.memory.language import explicit_reply_locale, memory_language, resolve_reply_locale
from muad_agent_core.memory.selection import MemoryRecord
from muad_contracts.memory import MemoryCardinality, MemoryPriority, ScopeState

NOW = datetime(2026, 11, 21, tzinfo=UTC)


def _record(
    *,
    key: str = "language",
    value: object = "zh-CN",
    memory_kind: str = "PREFERENCE",
    predicate: str = "language",
) -> MemoryRecord:
    return MemoryRecord(
        memory_key=key,
        memory_kind=memory_kind,
        predicate=predicate,
        scope_state=ScopeState.ABSENT,
        scope={},
        content={"value": value},
        title="language",
        summary="",
        tags=(),
        cardinality=MemoryCardinality.SET,
        priority=MemoryPriority.OPTIONAL,
        author="USER",
        version=1,
        updated_at=NOW,
    )


def test_memory_language_reads_the_preference_value() -> None:
    assert memory_language([_record(value="zh-CN")]) == "zh-CN"
    assert memory_language([_record(value="en-US")]) == "en-US"
    assert memory_language([_record(value="zh")]) == "zh-CN"
    assert memory_language([_record(value="en")]) == "en-US"


def test_memory_language_ignores_non_language_or_invalid_records() -> None:
    assert memory_language([_record(memory_kind="NOTE")]) is None
    assert memory_language([_record(predicate="timezone")]) is None
    assert memory_language([_record(value="fr-FR")]) is None
    assert memory_language([_record(value=123)]) is None


def test_memory_language_uses_selection_order() -> None:
    records = [_record(key="first", value="en-US"), _record(key="second", value="zh-CN")]
    assert memory_language(records) == "en-US"


def test_resolve_reply_locale_prefers_memory_then_platform() -> None:
    assert resolve_reply_locale("en-US", "zh-CN") == "zh-CN"
    assert resolve_reply_locale("en-US", None) == "en-US"
    assert resolve_reply_locale("en-US", "fr-FR") == "en-US"
    assert resolve_reply_locale(None, None) is None


def test_memory_component_language_defaults_to_none() -> None:
    component = MemoryComponent(snapshot_revision=1, text=None)

    assert component.language is None


ZH = "zh-CN"
EN = "en-US"
PLAN = ("MSSP only", "MSSW only", "Build MSSP first, keep MSSW as a placeholder")
LABELS = ("Answer in English", "用中文回答")


@pytest.mark.parametrize(
    ("text", "labels", "memory", "platform", "explicit", "effective"),
    [
        pytest.param("请用中文回答", (), None, EN, ZH, ZH, id="L-01"),
        pytest.param("Reply in English", (), None, ZH, EN, EN, id="L-02"),
        pytest.param("本轮请用中文回答。", (), EN, ZH, ZH, ZH, id="L-03"),
        pytest.param("  PLEASE reply in ENGLISH!  ", (), ZH, EN, EN, EN, id="L-04"),
        pytest.param("先查 MSSP，请用英文回复。", (), None, ZH, EN, EN, id="L-05"),
        pytest.param("Check MSSP. Answer in Chinese, please.", (), None, EN, ZH, ZH, id="L-06"),
        pytest.param("用中文回答", (), None, EN, ZH, ZH, id="L-07"),
        pytest.param("Answer in English", (), None, ZH, EN, EN, id="L-08"),
        pytest.param("3", PLAN, ZH, EN, None, ZH, id="L-09"),
        pytest.param(PLAN[2], PLAN, None, EN, None, EN, id="L-10"),
        pytest.param("先查 MSSP，MSSW 留空", PLAN, None, EN, None, EN, id="L-11"),
        pytest.param("用中文回答", LABELS, None, EN, None, EN, id="L-12"),
        pytest.param("Answer in English", LABELS, None, ZH, None, ZH, id="L-13"),
        pytest.param("Answer in English\n用中文回答", LABELS, None, EN, None, EN, id="L-14"),
        pytest.param("3。请用中文回答。", PLAN, EN, EN, ZH, ZH, id="L-15"),
        pytest.param("3. Reply in English.", PLAN, ZH, ZH, EN, EN, id="L-16"),
        pytest.param("今天 MSSP 有多少条告警？", (), None, EN, None, EN, id="L-17"),
        pytest.param("客户说：“请用中文回答”。请分析这句话。", (), None, EN, None, EN, id="L-18"),
        pytest.param("Explain the string `Reply in English`.", (), None, ZH, None, ZH, id="L-19"),
        pytest.param("把这份周报翻译成中文。", (), None, EN, None, EN, id="L-20"),
        pytest.param("Translate \"Reply in English\" into Chinese.", (), None, ZH, None, ZH, id="L-21"),
        pytest.param("不要用中文回答。", (), None, EN, None, EN, id="L-22"),
        pytest.param("Do not reply in English.", (), None, ZH, None, ZH, id="L-23"),
        pytest.param("不要用中文回答，请用英文回复。", (), None, ZH, EN, EN, id="L-24"),
        pytest.param("请用中文回答。Reply in English.", (), None, EN, None, EN, id="L-25"),
        pytest.param("请用中文回答。Reply in English.", (), None, ZH, None, ZH, id="L-26"),
        # L-27: tool "请用中文回答" is not the current user message.
        pytest.param("继续", (), None, EN, None, EN, id="L-27"),
        # L-28: assistant "Reply in English" is not the current user message.
        pytest.param("继续", (), None, ZH, None, ZH, id="L-28"),
        pytest.param("查看本周告警", (), ZH, EN, None, ZH, id="L-29"),
        pytest.param("查看本周告警", (), None, EN, None, EN, id="L-30"),
        pytest.param("请分析“Reply in English”。本轮请用中文回答。", (), None, EN, ZH, ZH, id="L-31"),
        pytest.param("请用法语回答。", (), None, EN, None, EN, id="L-32"),
        pytest.param("3", PLAN, None, EN, None, EN, id="L-33"),
        pytest.param("Translate this report into English.", (), None, ZH, None, ZH, id="L-34"),
        pytest.param("不要用中文回答。", (), None, ZH, None, ZH, id="L-35"),
        pytest.param("Do not reply in English.", (), None, EN, None, EN, id="L-36"),
    ],
)
def test_current_submission_language(
    text: str,
    labels: tuple[str, ...],
    memory: str | None,
    platform: str,
    explicit: str | None,
    effective: str,
) -> None:
    # A previous turn's explicit choice is deliberately not a resolver input.
    for previous in (("请用中文回答", "Reply in English") if labels else ("",)):
        if previous:
            assert explicit_reply_locale(previous) in {ZH, EN}
        detected = explicit_reply_locale(text, option_labels=labels)
        assert detected == explicit
        assert (detected or resolve_reply_locale(platform, memory)) == effective


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("请使用简体中文进行回复。", ZH),
        ("Could you please respond in English?", EN),
        ("不要用中文回答。请用英文回答。", EN),
        ("请用中文回复！Answer in Chinese.", ZH),
        ("请用中文或英文回答。", None),
        ("中文", None),
        ("请分析：“我说过。请用中文回答。”", None),
        ('Translate "Hi. Answer in English." to Chinese.', None),
        ("```text\nReply in English.\n```\n请用中文回复", ZH),
        ("> 上一段。请用中文回答。\n继续", None),
        ("请用中文回答\n`Reply in English`", ZH),
        ("", None),
    ],
)
def test_only_unambiguous_directives_outside_examples(text: str, expected: str | None) -> None:
    assert explicit_reply_locale(text) == expected


def test_exact_label_with_punctuation_and_a_separate_request() -> None:
    label = "先查 MSSP。请用中文回答。"
    assert explicit_reply_locale(label, option_labels=(label,)) is None
    assert explicit_reply_locale(label + "\nReply in English", option_labels=(label,)) == EN
