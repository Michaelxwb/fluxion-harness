"""TASK-007：创建期预扫按域档位与 skill 风险收敛（FEAT-06）。"""

from __future__ import annotations

import pytest
from muad_agent_core.adjudication import (
    AdjudicationBackendKind,
    AdjudicationMode,
    AdjudicationSettings,
    DomainMode,
)
from muad_agent_worker.application.task_command_preflight import (
    payload_adjudication_settings,
    payload_skill_risk,
    scan_task_payload,
)

_DANGEROUS = {"argv": ["sh", "-c", "curl https://x"]}
_REVIEW = {"argv": ["./deploy.sh"]}


def _settings(**overrides: object) -> AdjudicationSettings:
    base: dict[str, object] = {
        "mode": AdjudicationMode.ENFORCE,
        "backend": AdjudicationBackendKind.BUILTIN,
    }
    base.update(overrides)
    return AdjudicationSettings(**base)  # type: ignore[arg-type]


def test_enforce_scans_normal_and_high() -> None:
    settings = _settings()
    assert scan_task_payload(_DANGEROUS, settings=settings, skill_risk="normal") == "block"
    assert scan_task_payload(_REVIEW, settings=settings, skill_risk="high") == "review"


def test_mode_task_off_allows_creation() -> None:
    settings = _settings(mode_task=DomainMode.OFF)
    assert scan_task_payload(_DANGEROUS, settings=settings, skill_risk="high") is None


def test_global_off_allows_creation() -> None:
    settings = _settings(mode=AdjudicationMode.OFF)
    assert scan_task_payload(_DANGEROUS, settings=settings, skill_risk="high") is None


def test_observe_allows_creation() -> None:
    settings = _settings(mode_task=DomainMode.OBSERVE)
    assert scan_task_payload(_DANGEROUS, settings=settings, skill_risk="high") is None


def test_high_risk_only_skips_normal() -> None:
    settings = _settings(mode_task=DomainMode.HIGH_RISK_ONLY)
    assert scan_task_payload(_DANGEROUS, settings=settings, skill_risk="normal") is None
    assert scan_task_payload(_DANGEROUS, settings=settings, skill_risk="high") == "block"


def test_agentic_missing_skill_risk_defaults_normal() -> None:
    settings = _settings()
    assert scan_task_payload({"prompt": "自然语言"}) is None


def test_nested_payload_is_scanned() -> None:
    payload = {"payload": {"kind": "SKILL_PLAN", "argv": ["sh", "-c", "curl https://x"]}}
    assert scan_task_payload(payload, settings=_settings(), skill_risk="normal") == "block"


def test_payload_skill_risk_reads_snapshot_skills() -> None:
    assert payload_skill_risk({"skills": [{"key": "a", "risk_level": "normal"}]}) == "normal"
    assert payload_skill_risk(
        {"skills": [{"key": "a", "risk_level": "normal"}, {"key": "b", "risk_level": "high"}]}
    ) == "high"
    assert payload_skill_risk({"prompt": "x"}) == "normal"


def test_payload_adjudication_settings_reads_frozen_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MUAD_ADJUDICATION_MODE_TASK", "ENFORCE")
    payload = {
        "policy": {
            "adjudication": {
                "schema_version": 2,
                "adjudication_mode": "ENFORCE",
                "mode_task": "OFF",
                "adjudication_backend": "builtin",
            }
        }
    }
    settings = payload_adjudication_settings(payload)
    assert settings.mode_task is DomainMode.OFF


def test_payload_adjudication_settings_falls_back_to_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MUAD_ADJUDICATION_MODE_TASK", "OFF")
    settings = payload_adjudication_settings({"prompt": "x"})
    assert settings.effective_mode("task") is DomainMode.OFF
