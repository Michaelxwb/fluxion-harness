"""Runner exceptions shared with hosts that track execution authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent.termination import TerminationSnapshot


class RunnerError(RuntimeError):
    def __init__(self, message: str) -> None:
        self.message = message
        #: 终止快照由 Kernel 顶层边界挂上；Runtime 用同一份事实收尾（design §4.3）。
        self.termination: TerminationSnapshot | None = None
        super().__init__(message)


class RunnerCancelled(RunnerError):
    pass
