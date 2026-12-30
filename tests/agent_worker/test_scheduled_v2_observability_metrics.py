"""TASK-007：Worker 调度观测指标、延迟桶与结构化日志字段约定。"""

from __future__ import annotations

import math
import re
import uuid

import pytest
from fastapi import FastAPI
from muad_agent_worker.metrics import (
    CATALOG,
    MAINTENANCE_LEADER_COORDINATION_METRIC,
    MAINTENANCE_SCAN_METRIC,
    SCHEDULE_ADMISSION_DURATION_SECONDS,
    SCHEDULE_ADMISSION_METRIC,
    SCHEDULE_FIRE_CLAIM_METRIC,
    SCHEDULE_FIRE_LEASE_LOST_METRIC,
    SCHEDULE_INVALID_STATE_METRIC,
    SCHEDULE_LOG_FIELDS,
    SCHEDULE_PRECHECK_RACED_METRIC,
    install_worker_metrics,
    record_latency,
    structured_log_fields,
)
from muad_api import metrics as api_metrics
from muad_api import render_metrics

pytestmark = pytest.mark.unit

SAMPLE_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)(?P<labels>\{.*\})?\s+(?P<value>[0-9eE+\-.]+)$"
)
# 公开指标名与边界独立于生产分桶实现。
BUCKETS = (
    (0.0005, "500us"), (0.001, "1ms"), (0.002, "2ms"), (0.005, "5ms"),
    (0.01, "10ms"), (0.02, "20ms"), (0.05, "50ms"), (0.1, "100ms"),
    (0.25, "250ms"), (0.5, "500ms"), (1.0, "1s"), (2.0, "2s"),
    (5.0, "5s"), (10.0, "10s"), (30.0, "30s"),
)
NEW_METRICS = {
    SCHEDULE_ADMISSION_METRIC: ("status",),
    SCHEDULE_ADMISSION_DURATION_SECONDS: (),
    SCHEDULE_FIRE_LEASE_LOST_METRIC: (),
    SCHEDULE_INVALID_STATE_METRIC: ("reason",),
    SCHEDULE_PRECHECK_RACED_METRIC: (),
    SCHEDULE_FIRE_CLAIM_METRIC: ("outcome",),
    MAINTENANCE_LEADER_COORDINATION_METRIC: ("source", "outcome"),
    MAINTENANCE_SCAN_METRIC: ("loop", "runner"),
}


def _samples(text: str) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    result: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        matched = SAMPLE_PATTERN.match(line.strip())
        if matched is None:
            continue
        labels: list[tuple[str, str]] = []
        raw = matched.group("labels")
        if raw:
            for pair in raw[1:-1].split(","):
                name, _, value = pair.partition("=")
                labels.append((name.strip(), value.strip().strip('"')))
        result[(matched.group("name"), tuple(sorted(labels)))] = float(
            matched.group("value")
        )
    return result


def _value(samples: dict[tuple[str, tuple[tuple[str, str], ...]], float], name: str, **labels: str) -> float:
    return samples.get((name, tuple(sorted(labels.items()))), 0.0)


def _quantile(samples: dict[tuple[str, tuple[tuple[str, str], ...]], float], q: float) -> float:
    count = _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_count")
    assert count > 0
    rank = q * count
    previous_count = 0.0
    previous_bound = 0.0
    for bound, suffix in BUCKETS:
        cumulative = _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_le_{suffix}")
        if cumulative >= rank:
            if cumulative == previous_count:
                return bound
            fraction = (rank - previous_count) / (cumulative - previous_count)
            return previous_bound + (bound - previous_bound) * fraction
        previous_count = cumulative
        previous_bound = bound
    return previous_bound


def test_latency_catalog_and_new_metrics_are_declared_without_traffic() -> None:
    declared = {name: (kind, labels) for name, kind, labels, _help in CATALOG}
    assert declared[SCHEDULE_ADMISSION_DURATION_SECONDS] == ("histogram", ())
    for name, labels in NEW_METRICS.items():
        assert name in declared, f"{name} 未登记 CATALOG"
        assert declared[name][1] == labels
    install_worker_metrics(FastAPI())
    text = render_metrics()
    for name in NEW_METRICS:
        assert f"# TYPE {name} " in text, f"{name} 无流量时未出现在 /metrics 目录"


def test_record_latency_buckets_are_cumulative_and_clamp_negative_samples() -> None:
    record_latency("test_latency_negative", -5.0)
    text = render_metrics()
    samples = _samples(text)
    assert _value(samples, "test_latency_negative_sum") == 0.0
    assert _value(samples, "test_latency_negative_count") == 1
    for _, suffix in BUCKETS:
        assert _value(samples, f"test_latency_negative_le_{suffix}") == 1


def test_cumulative_buckets_include_exact_bound_and_no_other_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    for bound, _ in BUCKETS:
        for value in (math.nextafter(bound, 0.0), bound, math.nextafter(bound, math.inf)):
            monkeypatch.setattr(api_metrics, "REGISTRY", api_metrics.MetricsRegistry())
            record_latency("probe", value)
            actual = _samples(render_metrics())
            expected = {(f"probe_le_{s}", ()): 1.0 for limit, s in BUCKETS if value <= limit}
            expected[("probe_count", ())] = 1.0
            expected[("probe_sum", ())] = float(f"{value:g}")
            assert actual == expected


def test_record_latency_separates_labels_and_computes_p95_p99(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_metrics, "REGISTRY", api_metrics.MetricsRegistry())
    record_latency("test_latency_labels", 0.01, {"status": "ok"})
    record_latency("test_latency_labels", 1.0, {"status": "fail"})
    samples = _samples(render_metrics())
    assert _value(samples, "test_latency_labels_count", status="ok") == 1
    assert _value(samples, "test_latency_labels_count", status="fail") == 1
    assert _value(samples, "test_latency_labels_le_10ms", status="ok") == 1
    assert _value(samples, "test_latency_labels_le_10ms", status="fail") == 0
    assert _value(samples, "test_latency_labels_le_1s", status="fail") == 1

    for seconds in (0.001, 0.01, 0.1, 1.0):
        record_latency(SCHEDULE_ADMISSION_DURATION_SECONDS, seconds)
    samples = _samples(render_metrics())
    assert _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_count") == 4
    assert math.isclose(
        _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_sum"),
        1.111,
        rel_tol=1e-9,
    )
    assert _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_le_1ms") == 1
    assert _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_le_10ms") == 2
    assert _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_le_100ms") == 3
    assert _value(samples, f"{SCHEDULE_ADMISSION_DURATION_SECONDS}_le_1s") == 4
    p95 = _quantile(samples, 0.95)
    p99 = _quantile(samples, 0.99)
    assert math.isclose(p95, 0.9, abs_tol=1e-9)
    assert math.isclose(p99, 0.98, abs_tol=1e-9)
    assert 0 < p95 < p99 <= 1.0


def test_structured_log_fields_whitelist_rejects_internal_or_secret_data() -> None:
    schedule_id = str(uuid.uuid4())
    fields = structured_log_fields(
        tenant_id="tenant-1",
        schedule_id=schedule_id,
        execution_id=str(uuid.uuid4()),
        reason="LEASE_LOST",
        code="CREDENTIAL_CHANGED",
        expected_revision=1,
        actual_revision=2,
        slots_consumed=3,
        duration_ms=1.25,
    )
    assert set(fields) <= SCHEDULE_LOG_FIELDS
    assert fields["schedule_id"] == schedule_id
    assert fields["expected_revision"] == 1

    for forbidden in (
        "api_key",
        "secret",
        "token",
        "payload",
        "prompt",
        "route_id",
        "message",
        "content",
    ):
        with pytest.raises(ValueError, match="not allowlisted"):
            structured_log_fields(**{forbidden: "secret-canary"})
    with pytest.raises(ValueError, match="single line"):
        structured_log_fields(reason="bad\nline")
    with pytest.raises(ValueError, match="finite"):
        structured_log_fields(duration_ms=float("nan"))
    with pytest.raises(ValueError, match="scalar"):
        structured_log_fields(reason={"nested": "body"})
    assert len(structured_log_fields(reason="x" * 400)["reason"]) == 256
