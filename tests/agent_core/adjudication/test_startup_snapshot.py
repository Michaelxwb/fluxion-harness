"""F19：宽松档启动快照（结构化日志字段 + 启动指标）。"""

from __future__ import annotations

from typing import Any

from muad_agent_core.adjudication import metrics as adjudication_metrics
from muad_agent_core.adjudication.settings import (
    AdjudicationMode,
    AdjudicationSettings,
    DomainMode,
)
from muad_agent_core.adjudication.startup import (
    build_startup_snapshot,
    emit_startup_snapshot,
    is_loose,
)


def test_snapshot_fields_shape() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.ENFORCE, mode_skill=DomainMode.HIGH_RISK_ONLY
    )
    snapshot = build_startup_snapshot(settings, source="env")
    assert snapshot["adjudication_mode"] == "ENFORCE"
    assert snapshot["mode_skill"] == "HIGH_RISK_ONLY"
    assert snapshot["mode_task"] == "ENFORCE"  # 未单独配，继承全局
    assert snapshot["source"] == "env"


def test_strict_is_not_loose() -> None:
    settings = AdjudicationSettings()
    assert is_loose(build_startup_snapshot(settings, source="env")) is False


def test_global_observe_is_loose() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.OBSERVE)
    assert is_loose(build_startup_snapshot(settings, source="env")) is True


def test_domain_off_is_loose() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.ENFORCE, mode_task=DomainMode.OFF
    )
    assert is_loose(build_startup_snapshot(settings, source="env")) is True


def test_emit_records_startup_metric_when_loose(monkeypatch: Any) -> None:
    captured: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(
        adjudication_metrics,
        "record_counter",
        lambda name, value, labels: captured.append((name, labels)),
    )
    emit_startup_snapshot(AdjudicationSettings(mode=AdjudicationMode.OBSERVE), source="env")
    assert captured
    name, labels = captured[0]
    assert name == adjudication_metrics.ADJUDICATION_STARTUP_METRIC
    assert labels["leak"] == "true"
    assert labels["adjudication_mode"] == "OBSERVE"


def test_emit_no_metric_when_strict(monkeypatch: Any) -> None:
    captured: list[Any] = []
    monkeypatch.setattr(
        adjudication_metrics,
        "record_counter",
        lambda name, value, labels: captured.append((name, labels)),
    )
    emit_startup_snapshot(AdjudicationSettings(), source="env")
    assert captured == []
