"""review 重放：从检查点事实推导"已批准未派发"命令集合，供 policy 跳过审核后原样重放。

检查点记录一条待确认命令的三态（design §3.2.4/§3.5.3）：
- review 无 outcome（仍 review）：继续等，不重放；
- review_outcome=approved 且"未派发"：批准 → 重放只跳审核、其余照常、按冻结参数不换入口；
- review_outcome=rejected：拒绝 → COMMAND_BLOCKED 终态。

重放的"同身份"由上游保证：以冻结的 `PreparedCall`（tool_call_id + prepared_args_hash +
冻结参数 + final_command_hash）重建，不重新 prepare、不换入口。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

#: 检查点里表示"已人工批准、尚未派发"的标记值。
APPROVED = "approved"
REJECTED = "rejected"
REVIEW = "review"


def approved_call_ids(records: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """从检查点记录中取"approved 且未派发"的命令 id，交给 policy 的 `approved_reviews`。

    - 仅取 `adjudication == review` 且 `review_outcome == approved` 且尚未派发（无 execution）的项；
    - 拒绝项不放入（重放时由 policy 走拒绝终态，而非放行）。
    """
    approved: set[str] = set()
    for record in records:
        if record.get("adjudication") != REVIEW:
            continue
        if record.get("review_outcome") != APPROVED:
            continue
        if record.get("dispatched"):
            continue
        call_id = record.get("tool_call_id")
        if isinstance(call_id, str) and call_id:
            approved.add(call_id)
    return frozenset(approved)


def rejected_call_ids(records: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """从检查点记录中取"已拒绝"的命令 id（重放收为 COMMAND_BLOCKED 终态）。"""
    rejected: set[str] = set()
    for record in records:
        if record.get("adjudication") != REVIEW:
            continue
        if record.get("review_outcome") != REJECTED:
            continue
        call_id = record.get("tool_call_id")
        if isinstance(call_id, str) and call_id:
            rejected.add(call_id)
    return frozenset(rejected)
