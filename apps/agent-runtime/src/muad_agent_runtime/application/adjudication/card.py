"""review 人工卡契约：标准 confirmation 载荷（命令原文 + 原因 + approve/reject）。

卡片**不展示** score/findings/trace 等审核工具附加信息——`WebchatConfirmation` DTO 本身
没有这些字段，从契约上就杜绝透传。WebChat 与所有外部 IM surface 共用这份载荷，通道侧
无需特判（走共享 `interrupt.required → confirmation.required` 映射）。
"""

from __future__ import annotations

from typing import Any

#: review 卡中断类型（与 run_resume 的 COMMAND_REVIEW_INTERRUPT 同值）。
COMMAND_REVIEW_INTERRUPT = "COMMAND_REVIEW"

APPROVE = "approve"
REJECT = "reject"

#: 只允许点选，不允许自由文本，避免绕过固定选项乱填。
APPROVE_REJECT_OPTIONS: tuple[dict[str, str], ...] = (
    {"value": APPROVE, "label": "批准"},
    {"value": REJECT, "label": "拒绝"},
)


def normalize_decision(raw_input: str) -> str:
    """把人工输入收敛为 approve/reject：非法一律视为拒绝（fail-closed）。"""
    return APPROVE if raw_input.strip().lower() in {"approve", "批准", "同意"} else REJECT


def command_review_confirmation(
    *,
    submission_id: str,
    source_event_id: str,
    command_text: str,
    reason: str,
    expires_at: Any,
) -> dict[str, Any]:
    """构造 `WebchatConfirmation` 兼容载荷：命令原文 + 原因 + approve/reject，无附加信息。"""
    prompt = f"命令执行需人工确认：\n{command_text}"
    if reason:
        prompt = f"{prompt}\n原因：{reason}"
    return {
        "submission_id": submission_id,
        "source_event_id": source_event_id,
        "prompt": prompt,
        "options": [dict(option) for option in APPROVE_REJECT_OPTIONS],
        "expires_at": expires_at,
        "multi_select": False,
        "free_text": False,
        "allow_custom": False,
    }
