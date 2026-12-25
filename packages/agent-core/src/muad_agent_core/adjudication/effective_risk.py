"""Run `effective_risk` 抬升 SQL 的**单一来源**（runtime 与 worker 共用，避免两套同义 SQL 漂移）。

`runtime.run_record.effective_risk` 是 Run 已进入 skill 的最高风险，只升不降、幂等、前向生效。

**勿用 `GREATEST`**：`effective_risk` 是 text，`GREATEST` 按字典序比较（`'normal' > 'high'`），
会把 high 永远压成 normal；这里用显式 `CASE` 表达「high 优先、其余 normal」。

本模块只放 SQL 文本与纯逻辑，不 import sqlalchemy——`muad-agent-core` 不依赖它；执行留给
runtime / worker 各自的 session（见 `run_effective_risk.raise_effective_risk` 与
`skill_command_adjudication.raise_run_effective_risk`）。SQL 一律带 `tenant_id` 作用域，
即便 `run_id` 是全局唯一 UUID 也保留防御纵深。
"""

from __future__ import annotations

RAISE_EFFECTIVE_RISK_SQL = (
    "UPDATE runtime.run_record SET effective_risk = CASE "
    "WHEN effective_risk = 'high' OR :risk = 'high' THEN 'high' "
    "ELSE 'normal' END "
    "WHERE id = :run_id AND tenant_id = :tenant_id RETURNING effective_risk"
)

#: 续跑/恢复时读回 Run 已抬升的风险（与 runtime 续跑同口径，F12）。
READ_EFFECTIVE_RISK_SQL = (
    "SELECT effective_risk FROM runtime.run_record WHERE id = :run_id AND tenant_id = :tenant_id"
)
