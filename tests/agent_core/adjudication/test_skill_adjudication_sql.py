"""F4：worker 抬升 Run effective_risk 的 SQL 必须带 tenant 过滤。"""

from __future__ import annotations

from muad_agent_worker.application.skill_command_adjudication import (
    _RAISE_EFFECTIVE_RISK_SQL,
)


def test_raise_effective_risk_is_tenant_scoped() -> None:
    assert "tenant_id = :tenant_id" in _RAISE_EFFECTIVE_RISK_SQL
    assert "WHERE id = :run_id AND tenant_id = :tenant_id" in _RAISE_EFFECTIVE_RISK_SQL
