"""Canonical answer/close facts for normal human questions, plus their model note."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

MAX_QUESTION_CHARS = 240
MAX_LABEL_CHARS = 120
MAX_CUSTOM_CHARS = 240


def _short(value: object, limit: int) -> str:
    text = str(value or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def human_input_context_note(payload: Mapping[str, Any]) -> str | None:
    """Model-facing fact for an answered/closed normal human question.

    The note is deliberately conditional: a cancelled/expired turn may not produce
    any later answer, so the model must not promise one.
    """
    outcome = payload.get("outcome")
    if not isinstance(outcome, str):
        return None
    question = _short(payload.get("raw_question") or payload.get("question"), MAX_QUESTION_CHARS)
    question_part = f'question="{question}"' if question else "question=<unavailable>"
    if outcome == "ANSWERED":
        selections = payload.get("selections")
        selected: list[str] = []
        if isinstance(selections, list):
            for item in selections:
                if not isinstance(item, Mapping):
                    continue
                number = item.get("number")
                label = _short(item.get("label"), MAX_LABEL_CHARS)
                if number is None and not label:
                    continue
                selected.append(
                    f"{number}: \"{label}\"" if number is not None else f'"{label}"'
                )
        custom = payload.get("custom")
        custom_items = (
            [_short(item, MAX_CUSTOM_CHARS) for item in custom if str(item).strip()]
            if isinstance(custom, list)
            else []
        )
        if payload.get("free_text") is True:
            # 宽松回答：保留原题与原文，让模型把回答映射到选项或当作自定义答案；
            # 暂缓/拒绝现在作答同样是回答——确认后结束本轮，不再重复追问。
            parts = [question_part]
            input_text = _short(payload.get("input_text"), MAX_CUSTOM_CHARS)
            if input_text:
                parts.append(f'input="{input_text}"')
            parts.append("free_text=true")
            parts.append(
                "interpret the answer against the question and options; "
                "if it does not match an option, treat it as the user's own answer; "
                "if the user defers or declines to answer now, acknowledge briefly and end this "
                "turn: the question is closed; do not repeat it and do not tell the user to send /stop"
            )
            return (
                "[Human input result: ANSWERED; "
                + "; ".join(parts)
                + "; use this answer to continue the original task unless the user defers; "
                "do not ask the same question again; not a new user request]"
            )
        # 纯显式自定义回答（「答 X」）没有可回指的选项：不要把原题/选项再放进模型上下文，
        # 否则数字型自定义值（如「答 3」）会被模型误读成第 3 个选项。
        parts = [] if custom_items and not selected else [question_part]
        if selected:
            parts.append("selected=" + ", ".join(selected))
        if custom_items:
            parts.append("custom_literal=" + ", ".join(f'"{item}"' for item in custom_items))
            input_text = _short(payload.get("input_text"), MAX_CUSTOM_CHARS)
            if input_text:
                parts.append(f'input="{input_text}"')
            parts.append("the answer is exactly this custom text; do not map it to an option or label")
        return (
            "[Human input result: ANSWERED; "
            + "; ".join(parts)
            + "; use this answer to continue the original task; "
            "if this answer confirms a pending action, execute it immediately and do not ask for "
            "another confirmation; do not ask the same question again; not a new user request]"
        )
    if outcome in ("CANCELLED", "EXPIRED"):
        return (
            f"[Human input closed: {outcome}; {question_part}; "
            "the next message is a new request]"
        )
    return None
