"""MSS 命令审核能力（运行时门面）：共享实现 + 人工确认文案与审批重放。"""

from muad_agent_core.adjudication import *  # noqa: F401,F403
from muad_agent_core.adjudication import __all__ as _SHARED_ALL
from muad_agent_core.adjudication.metrics import install_recorder as _install_recorder

from ...metrics import record_counter as _record_counter
from .card import (
    COMMAND_REVIEW_INTERRUPT,
    command_review_prompt,
    normalize_decision,
)
from .replay import approved_call_ids, rejected_call_ids


# runtime 在门面导入时安装指标；worker 在 `worker/service.py` 装配处安装（二者共用同一指标名与标签）。
def _install_runtime_recorder(name: str, amount: float, labels: dict[str, str]) -> None:
    _record_counter(name, amount=amount, labels=labels)


_install_recorder(_install_runtime_recorder)

__all__ = [
    *_SHARED_ALL,
    "COMMAND_REVIEW_INTERRUPT",
    "command_review_prompt",
    "normalize_decision",
    "approved_call_ids",
    "rejected_call_ids",
]
