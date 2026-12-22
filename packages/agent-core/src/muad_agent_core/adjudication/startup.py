"""宽松档启动快照（RULE-D9 / design §3.4.5）。

启动时以**结构化日志 + 告警指标**记录当前进程生效的审核档位，作为「env 变更=重启=变更审计」
的等价物。宽松档（`OBSERVE`/`OFF`/`FAIL_OPEN`）额外自增一次启动指标，便于运维从日志/指标
确认「这个实例其实只观察不拦」。

两处启动点（agent-runtime / agent-worker 的 `main.py`）在 `AdjudicationConfigResolver.resolve()`
之后调用 `emit_startup_snapshot(settings, source="env")`。
"""

from __future__ import annotations

import json

from muad_logging import get_logger

from . import metrics as adjudication_metrics
from .settings import AdjudicationSettings

_LOGGER = get_logger(__name__)

_DOMAINS = ("skill", "chat", "task", "egress")
#: 视为「宽松」（只记录不拦或干脆不审）的档位值与 unavailable 动作。
_LOOSE_MODES = frozenset({"OBSERVE", "OFF"})


def build_startup_snapshot(settings: AdjudicationSettings, *, source: str) -> dict[str, object]:
    """组装启动快照字段（纯函数，便于单测断言）。"""
    snapshot: dict[str, object] = {
        "adjudication_mode": settings.mode.value,
        "on_unavailable": settings.on_unavailable.value,
        "backend": settings.backend.value,
        "source": source,
    }
    for domain in _DOMAINS:
        snapshot[f"mode_{domain}"] = settings.effective_mode(domain).value
    return snapshot


def is_loose(snapshot: dict[str, object]) -> bool:
    """是否处于任一宽松档（全局或任一域 OBSERVE/OFF，或 unavailable=FAIL_OPEN）。"""
    if snapshot.get("on_unavailable") == "FAIL_OPEN":
        return True
    if snapshot.get("adjudication_mode") in _LOOSE_MODES:
        return True
    return any(snapshot.get(f"mode_{d}") in _LOOSE_MODES for d in _DOMAINS)


def emit_startup_snapshot(settings: AdjudicationSettings, *, source: str) -> dict[str, object]:
    """打一条结构化日志；宽松档自增一次启动指标。返回快照字典。"""
    snapshot = build_startup_snapshot(settings, source=source)
    loose = is_loose(snapshot)
    _LOGGER.info(
        "adjudication startup snapshot: %s",
        json.dumps({**snapshot, "loose": loose}, ensure_ascii=False, sort_keys=True),
    )
    if loose:
        adjudication_metrics.record_counter(
            adjudication_metrics.ADJUDICATION_STARTUP_METRIC,
            1.0,
            {"adjudication_mode": str(snapshot["adjudication_mode"]), "leak": "true"},
        )
    return snapshot
