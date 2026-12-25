"""F2：worker 与 runtime 共用同一份抬升 SQL，且必须带 tenant 过滤。"""

from __future__ import annotations

from muad_agent_core.adjudication.effective_risk import RAISE_EFFECTIVE_RISK_SQL


def test_raise_effective_risk_is_tenant_scoped() -> None:
    assert "tenant_id = :tenant_id" in RAISE_EFFECTIVE_RISK_SQL
    assert "WHERE id = :run_id AND tenant_id = :tenant_id" in RAISE_EFFECTIVE_RISK_SQL


def test_worker_and_runtime_share_one_sql_constant() -> None:
    # F2：单一来源——runtime 与 worker 都从 agent-core 取同一常量，避免同义 SQL 漂移。
    from muad_agent_runtime.application import run_effective_risk
    from muad_agent_worker.application import skill_command_adjudication

    assert run_effective_risk.RAISE_EFFECTIVE_RISK_SQL is RAISE_EFFECTIVE_RISK_SQL
    assert skill_command_adjudication.RAISE_EFFECTIVE_RISK_SQL is RAISE_EFFECTIVE_RISK_SQL
