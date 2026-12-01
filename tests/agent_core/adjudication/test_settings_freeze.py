"""审核开关默认值与解析：默认 ENFORCE+FAIL_CLOSED+启用；非法值回落最严。"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    AdjudicationMode,
    AdjudicationSettings,
    OnUnavailable,
)


def test_defaults_are_enforce_fail_closed_enabled() -> None:
    settings = AdjudicationSettings()
    assert settings.mode is AdjudicationMode.ENFORCE
    assert settings.on_unavailable is OnUnavailable.FAIL_CLOSED
    assert settings.enabled is True


def test_parse_full() -> None:
    settings = AdjudicationSettings.parse(
        {"adjudication_mode": "OBSERVE", "on_unavailable": "FAIL_OPEN", "enabled": False}
    )
    assert settings.mode is AdjudicationMode.OBSERVE
    assert settings.on_unavailable is OnUnavailable.FAIL_OPEN
    assert settings.enabled is False


@pytest.mark.parametrize("raw", [None, {}, {"adjudication_mode": "banana"}, {"on_unavailable": 123}])
def test_parse_invalid_falls_back_to_strict_defaults(raw: object) -> None:
    settings = AdjudicationSettings.parse(raw)
    assert settings.mode is AdjudicationMode.ENFORCE
    assert settings.on_unavailable is OnUnavailable.FAIL_CLOSED


def test_parse_partial_keeps_other_default() -> None:
    settings = AdjudicationSettings.parse({"adjudication_mode": "OFF"})
    assert settings.mode is AdjudicationMode.OFF
    assert settings.on_unavailable is OnUnavailable.FAIL_CLOSED
