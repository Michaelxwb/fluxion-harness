"""FEAT-05：CRON 严格五段共享校验器与 Recurrence 契约。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from muad_contracts import Recurrence, validate_cron_expression
from pydantic import ValidationError

pytestmark = pytest.mark.contract

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("0 9 * * 1", "0 9 * * 1"),
        ("  */5 * * * *  ", "*/5 * * * *"),
        ("0 0 1,15 * *", "0 0 1,15 * *"),
        ("0 9-17/2 * * *", "0 9-17/2 * * *"),
        ("0  9 * * 1-5", "0 9 * * 1-5"),
        ("0 0 29 2 *", "0 0 29 2 *"),
    ],
)
def test_valid_standard_five_field_cron_is_normalized(raw: str, normalized: str) -> None:
    assert validate_cron_expression(raw) == normalized
    rule = Recurrence(kind="CRON", cron=raw, timezone="Asia/Shanghai")
    assert rule.cron == normalized


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "   ",
        "0 9 * *",
        "0 9 * * 1 2026",
        "@daily",
        "@hourly",
        "0 9 * * MON",
        "0 9 * JAN *",
        "0 9 ? * *",
        "0 9 L * *",
        "0 9 * * 5#2",
        "H 9 * * *",
        "R 9 * * *",
        "0 9 * * * *",
        "0 9 31 2 *",
        "0 9 31 4 *",
        "60 9 * * *",
        "0 25 * * *",
        "0 9 * * 8",
    ],
)
def test_invalid_extended_alias_or_impossible_cron_is_rejected(expr: str) -> None:
    with pytest.raises(ValueError):
        validate_cron_expression(expr)
    with pytest.raises(ValidationError):
        Recurrence(kind="CRON", cron=expr, timezone="UTC")


def test_once_recurrence_does_not_require_cron() -> None:
    rule = Recurrence(kind="ONCE", run_at=NOW, timezone="UTC")
    assert rule.cron is None
    assert rule.run_at == NOW
