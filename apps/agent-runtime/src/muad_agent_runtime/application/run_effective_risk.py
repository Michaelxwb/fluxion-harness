"""Run `effective_risk` 抬升（FEAT-05，design §3.4.4 / §3.5.3）。

`runtime.run_record.effective_risk` 是 Run 已调用 skill 的最高风险：只升不降、幂等、前向生效；
崩溃恢复直接读该列重建前向窗口，无需重放事件。

**勿用 `GREATEST`**：`effective_risk` 是 text，`GREATEST` 按字典序比较（`'normal' > 'high'`），
会把 high 永远压成 normal。这里用显式 `CASE` 表达"high 优先、其余 normal"。
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from muad_agent_core.adjudication.domain_resolver import RISK_HIGH, RISK_NORMAL, normalize_risk


def next_effective_risk(current: str | None, skill_risk: str | None) -> str:
    """与 SQL `CASE` 等价的纯逻辑：`high` 优先、只升不降；`None` 起步为 normal/high。"""
    risk = normalize_risk(skill_risk)
    if current == RISK_HIGH or risk == RISK_HIGH:
        return RISK_HIGH
    return RISK_NORMAL


async def raise_effective_risk(session: Any, run_id: Any, skill_risk: str | None) -> str:
    """把 Run 的 `effective_risk` 抬升为 max(当前, skill_risk)，返回抬升后的值。

    - 幂等：重复调用不改变结果；`high` 一旦写入永不降级；
    - `skill_risk` 缺失/非法按 high（fail-safe，A 维度）；
    - `WHERE id = :run_id` 行级更新；Run 不存在抛 `LookupError`（不静默吞掉）。
    """
    risk = normalize_risk(skill_risk)
    statement = sa.text(
        "UPDATE runtime.run_record SET effective_risk = CASE "
        "WHEN effective_risk = 'high' OR :risk = 'high' THEN 'high' "
        "ELSE 'normal' END "
        "WHERE id = :run_id RETURNING effective_risk"
    )
    value = await session.scalar(statement, {"run_id": run_id, "risk": risk})
    if value is None:
        raise LookupError(f"run_record not found: {run_id}")
    return str(value)
