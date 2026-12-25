"""review 人工确认契约：待确认文本提示（命令原文 + 原因）。

`ask_user` 已改为普通文本问答（提交 `b02e7dff`），结构化确认卡
（`ConfirmationCard`/`WebchatConfirmation` 卡片）形态已废弃。review 待确认与普通问答同构：
一条助手文本消息 + 用户文本回复，由 `normalize_decision` 收敛为 approve/reject。

提示**不展示** score/findings/trace 等审核工具附加信息——只承载命令原文 + `reason`，
从内容上就杜绝透传。WebChat 与所有外部 IM surface 共用这条文本，通道侧无需特判。
"""

from __future__ import annotations

#: review 待确认中断类型（与 run_resume 的 COMMAND_REVIEW_INTERRUPT 同值）。
COMMAND_REVIEW_INTERRUPT = "COMMAND_REVIEW"

APPROVE = "approve"
REJECT = "reject"


def normalize_decision(raw_input: str) -> str:
    """把人工输入收敛为 approve/reject：非法一律视为拒绝（fail-closed）。"""
    return APPROVE if raw_input.strip().lower() in {"approve", "批准", "同意"} else REJECT


def command_review_prompt(command_text: str, reason: str) -> str:
    """构造 review 待确认文本题干：命令原文 + 原因 + 回复指引，无附加信息。"""
    subject = command_text.strip() or "（本次调用没有可展示的命令文本，请确认这次工具调用）"
    lines = [f"命令执行需人工确认：\n{subject}"]
    if reason:
        lines.append(f"原因：{reason}")
    lines.append("")
    lines.append("请回复「批准」继续执行，回复「拒绝」或其他内容则拦截本次命令。")
    return "\n".join(lines)
