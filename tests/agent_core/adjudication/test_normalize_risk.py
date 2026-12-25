"""F17：`normalize_risk` 大小写/空白不敏感，缺失/非法一律 fail-safe high。"""

from __future__ import annotations

import pytest
from muad_agent_core.adjudication.domain_resolver import normalize_risk


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("high", "high"),
        ("normal", "normal"),
        ("HIGH", "high"),
        ("Normal", "normal"),
        (" high ", "high"),
        ("\tNORMAL\n", "normal"),
    ],
)
def test_normalize_risk_is_case_and_whitespace_insensitive(raw: str, expected: str) -> None:
    assert normalize_risk(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "banana", "中危", "hi"])
def test_normalize_risk_fails_safe_to_high(raw: str | None) -> None:
    assert normalize_risk(raw) == "high"
