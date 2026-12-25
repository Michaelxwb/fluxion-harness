"""审核降级可见性指标的可注入落点。

共享包不直接依赖任何服务的 metrics 实现：默认 no-op，由宿主（agent-runtime /
agent-worker）在装配时安装真实 writer，否则保持静默但行为不变。
"""

from __future__ import annotations

from collections.abc import Callable

#: 审核决策计数：`{risk_level, decision, skip_reason}`（替代旧 unreviewed 指标，不双写）。
ADJUDICATION_DECISIONS_METRIC = "adjudication_decisions_total"

#: 启动快照计数（F19/RULE-D9）：仅在宽松档（OBSERVE/OFF/FAIL_OPEN）自增一次，作为「宽松档
#: 生效=env 变更」的可审计留痕。标签 `{adjudication_mode, leak}` 由 startup 模块填。
ADJUDICATION_STARTUP_METRIC = "adjudication_startup_total"

Recorder = Callable[[str, float, dict[str, str]], None]


def _noop(name: str, amount: float = 1, labels: dict[str, str] | None = None) -> None:
    return None


#: 现役写点；默认 no-op，由宿主安装。
record_counter: Recorder = _noop


def install_recorder(recorder: Recorder | None) -> None:
    """安装真实 writer；传 None 恢复 no-op。"""

    global record_counter
    record_counter = recorder or _noop
