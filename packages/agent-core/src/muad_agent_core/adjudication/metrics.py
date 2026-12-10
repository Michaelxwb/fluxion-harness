"""审核降级可见性指标的可注入落点。

共享包不直接依赖任何服务的 metrics 实现：默认 no-op，由宿主（agent-runtime /
agent-worker）在装配时安装真实 writer，否则保持静默但行为不变。
"""

from __future__ import annotations

from collections.abc import Callable

#: 宽松档放行但未审核的高危命令计数（OBSERVE / FAIL_OPEN）。
ADJUDICATION_UNREVIEWED_METRIC = "adjudication_unreviewed_total"

Recorder = Callable[[str, float, dict[str, str]], None]


def _noop(name: str, amount: float = 1, labels: dict[str, str] | None = None) -> None:
    return None


#: 现役写点；默认 no-op，由宿主安装。
record_counter: Recorder = _noop


def install_recorder(recorder: Recorder | None) -> None:
    """安装真实 writer；传 None 恢复 no-op。"""

    global record_counter
    record_counter = recorder or _noop
