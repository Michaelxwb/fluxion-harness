"""Deterministic text answers for normal human questions.

The parser maps what the user typed to the persisted option order.  It never
guesses from model output, never lets an invalid answer consume the interrupt,
and never needs the raw option id on text channels (WebChat cards may still
submit ids explicitly).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..infrastructure.models.runtime import RunInterrupt

_POSITION = re.compile(r"^(?:选|选择|select|choose)\s*(\d+)$", re.IGNORECASE)
_ORDINAL = re.compile(r"^第\s*(\d+)\s*个$")
_NUMBER = re.compile(r"^(\d+)$")
_ANSWER_PREFIXES = ("答", "answer")
_SPLIT = re.compile(r"[,，\n]")


@dataclass(frozen=True, slots=True)
class HumanOption:
    number: int
    id: str
    label: str


@dataclass(frozen=True, slots=True)
class ParsedHumanInput:
    selections: tuple[HumanOption, ...] = ()
    custom: tuple[str, ...] = ()
    free_text: bool = False

    def display_text(self) -> str:
        """写入历史/回答事实的用户可读文本：标签在前，自定义原文在后。"""
        parts = [option.label for option in self.selections]
        parts.extend(self.custom)
        return "、".join(parts)


@dataclass(frozen=True, slots=True)
class StructuredHumanAnswer:
    """WebChat 卡片提交的结构化答案：选项 id 与自定义原文永不互相解释。"""

    option_ids: tuple[str, ...] = ()
    custom_text: str | None = None


def parse_structured_answer(
    answer: StructuredHumanAnswer,
    options: Sequence[HumanOption],
    *,
    allow_custom: bool,
    multi_select: bool,
) -> ParsedHumanInput:
    """按结构化字段回答；不经过编号/`答` 前缀/逗号等文本语法。"""
    if not options:
        custom = (answer.custom_text.strip(),) if answer.custom_text else ()
        if not custom:
            raise HumanInputInvalid("EMPTY")
        return ParsedHumanInput(custom=custom, free_text=True)

    selections: list[HumanOption] = []
    seen: set[str] = set()
    for option_id in answer.option_ids:
        matched = next((option for option in options if option.id == option_id), None)
        if matched is None:
            raise HumanInputInvalid("NOT_AN_OPTION")
        if matched.id in seen:
            raise HumanInputInvalid("DUPLICATE")
        seen.add(matched.id)
        selections.append(matched)

    custom_text = answer.custom_text.strip() if answer.custom_text else ""
    custom = (custom_text,) if custom_text else ()
    if custom and not allow_custom:
        raise HumanInputInvalid("CUSTOM_NOT_ALLOWED")
    if not selections and not custom:
        raise HumanInputInvalid("EMPTY")
    if not multi_select:
        if len(selections) > 1:
            raise HumanInputInvalid("NOT_SINGLE")
        if selections and custom:
            raise HumanInputInvalid("OPTION_AND_CUSTOM")
    return ParsedHumanInput(selections=tuple(selections), custom=custom)


class HumanInputInvalid(ValueError):
    """The text does not answer the current question; the interrupt stays open."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def options_of(raw: object) -> tuple[HumanOption, ...]:
    if not isinstance(raw, list):
        return ()
    options: list[HumanOption] = []
    for number, item in enumerate(raw, start=1):
        if not isinstance(item, Mapping):
            continue
        option_id = item.get("id")
        if not isinstance(option_id, str):
            continue
        label = item.get("name") or item.get("label") or option_id
        options.append(HumanOption(number=number, id=option_id, label=str(label)))
    return tuple(options)


def parse_human_input(
    text: str,
    options: Sequence[HumanOption],
    *,
    allow_custom: bool,
    multi_select: bool,
    accept_option_ids: bool = False,
) -> ParsedHumanInput:
    """Parse one text answer against the persisted option order."""
    raw = text.strip()
    if not raw:
        raise HumanInputInvalid("EMPTY")
    if not options:
        return ParsedHumanInput(free_text=True)

    if multi_select:
        return _parse_multi(
            raw,
            options,
            allow_custom=allow_custom,
            accept_option_ids=accept_option_ids,
        )

    if accept_option_ids:
        matched = next((option for option in options if option.id == raw), None)
        if matched is not None:
            return ParsedHumanInput(selections=(matched,))

    position = _position(raw)
    if position is not None:
        if 1 <= position <= len(options):
            return ParsedHumanInput(selections=(options[position - 1],))
        raise HumanInputInvalid("OUT_OF_RANGE")

    # 精确标签优先于 `答/answer` 命令前缀：标签本身可以以 "Answer ..." 开头。
    label = _exact_option(raw, options, accept_option_ids=False)
    if label is not None:
        return ParsedHumanInput(selections=(label,))

    custom = _strip_answer_prefix(raw)
    if custom is not None:
        if allow_custom and custom:
            return ParsedHumanInput(custom=(custom,))
        raise HumanInputInvalid("CUSTOM_NOT_ALLOWED")

    if allow_custom:
        return ParsedHumanInput(custom=(raw,))
    raise HumanInputInvalid("NOT_AN_OPTION")


def _parse_multi(
    raw: str,
    options: Sequence[HumanOption],
    *,
    allow_custom: bool,
    accept_option_ids: bool,
) -> ParsedHumanInput:
    selections: list[HumanOption] = []
    custom: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        direct = _exact_option(stripped, options, accept_option_ids=accept_option_ids)
        if direct is not None:
            if any(item.id == direct.id for item in selections):
                raise HumanInputInvalid("DUPLICATE")
            selections.append(direct)
            continue
        custom_line = _strip_answer_prefix(stripped)
        if custom_line is not None:
            if custom_line:
                if not allow_custom:
                    raise HumanInputInvalid("CUSTOM_NOT_ALLOWED")
                custom.append(custom_line)
            continue
        for token in _SPLIT.split(stripped):
            token = token.strip()
            if not token:
                continue
            matched = _multi_option(token, options, accept_option_ids=accept_option_ids)
            if matched is not None:
                if any(item.id == matched.id for item in selections):
                    raise HumanInputInvalid("DUPLICATE")
                selections.append(matched)
                continue
            if accept_option_ids and allow_custom:
                # WebChat's custom input submits raw text as its own line.
                custom.append(token)
                continue
            if _position(token) is None:
                raise HumanInputInvalid("NOT_A_POSITION")
            raise HumanInputInvalid("OUT_OF_RANGE")
    if not selections and not custom:
        raise HumanInputInvalid("EMPTY")
    if not selections and not (accept_option_ids and allow_custom):
        raise HumanInputInvalid("NOT_A_POSITION")
    return ParsedHumanInput(selections=tuple(selections), custom=tuple(custom))


def _strip_answer_prefix(raw: str) -> str | None:
    """`答 <文本>` / `answer <文本>`：中文前缀可紧贴，英文前缀要求空白边界。"""
    for prefix in _ANSWER_PREFIXES:
        if raw[: len(prefix)].casefold() != prefix.casefold():
            continue
        rest = raw[len(prefix) :]
        if prefix.isascii() and rest and not rest[0].isspace():
            continue
        return rest.strip()
    return None


def _exact_option(
    raw: str, options: Sequence[HumanOption], *, accept_option_ids: bool
) -> HumanOption | None:
    """整行精确匹配：已接受的 option id 或唯一 label（多选也不拆含逗号的 label）。"""
    if accept_option_ids:
        matched = next((option for option in options if option.id == raw), None)
        if matched is not None:
            return matched
    labels = [option for option in options if option.label.strip() == raw]
    return labels[0] if len(labels) == 1 else None


def _multi_option(
    token: str, options: Sequence[HumanOption], *, accept_option_ids: bool
) -> HumanOption | None:
    if accept_option_ids:
        matched = next((option for option in options if option.id == token), None)
        if matched is not None:
            return matched
    position = _position(token)
    if position is not None:
        if not 1 <= position <= len(options):
            raise HumanInputInvalid("OUT_OF_RANGE")
        return options[position - 1]
    return None


def _position(token: str) -> int | None:
    for pattern in (_POSITION, _ORDINAL, _NUMBER):
        match = pattern.fullmatch(token.strip())
        if match is not None:
            return int(match.group(1))
    return None


def _raw_question(interrupt: RunInterrupt) -> str:
    """未渲染的原始问题；旧行没有该字段时回退到 prompt_text。"""
    meta = interrupt.proposal_json or {}
    raw = meta.get("question")
    return raw if isinstance(raw, str) and raw.strip() else interrupt.prompt_text


def human_input_invalid_data(interrupt: RunInterrupt) -> dict[str, Any]:
    """Minimal correction payload; text channels never receive raw option ids."""
    options = options_of(interrupt.options_json)
    meta = interrupt.proposal_json or {}
    data: dict[str, Any] = {
        "interrupt_id": str(interrupt.id),
        # prompt_text 是已经渲染过选项/指引的完整正文；纠错回执只放原始问题，避免整块重复。
        "question": _raw_question(interrupt),
        "options": [{"number": option.number, "label": option.label} for option in options],
        "allow_custom": bool(meta.get("allow_custom")) if options else True,
        "multi_select": bool(meta.get("multi_select")) and bool(options),
    }
    if interrupt.expires_at is not None:
        data["expires_at"] = interrupt.expires_at.isoformat()
    return data


def human_input_closed_data(interrupt: RunInterrupt, outcome: str) -> dict[str, Any]:
    return {
        "reason": outcome,
        "interrupt_id": str(interrupt.id),
        "question": _raw_question(interrupt),
    }


__all__ = [
    "HumanInputInvalid",
    "HumanOption",
    "ParsedHumanInput",
    "StructuredHumanAnswer",
    "human_input_closed_data",
    "human_input_invalid_data",
    "options_of",
    "parse_human_input",
    "parse_structured_answer",
]
