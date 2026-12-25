"""TASK-005：skill 风险标记在快照冻结/传播（v3 `_skill_entry` / v4 `SnapshotSkill`）与审核冻结段。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from muad_agent_core.adjudication.settings import (
    ADJUDICATION_POLICY_SCHEMA_VERSION,
    AdjudicationMode,
    AdjudicationSettings,
    DomainMode,
    OnUnavailable,
)
from muad_agent_runtime.application.run_service import (
    adjudication_settings_of,
    snapshot_policy,
)
from muad_agent_worker.application.schedule_admission import _snapshot_skills
from muad_contracts import (
    ResolvedAgent,
    ResolvedModel,
    ResolvedSkill,
    SkillExecutionMode,
    SkillSource,
    WorkspaceRef,
)
from muad_contracts.scheduling import SnapshotSkill
from muad_contracts.snapshot import build_task_snapshot
from pydantic import ValidationError


def _skill(risk_level: str | None = "normal") -> ResolvedSkill:
    kwargs: dict[str, Any] = {
        "skill_id": uuid.uuid4(),
        "artifact_id": uuid.uuid4(),
        "key": "s1",
        "name": "Skill 1",
        "description": "demo",
        "version": "1.0.0",
        "checksum": "sha256:" + "0" * 64,
        "storage_key": "skills/s1",
        "execution_mode": SkillExecutionMode.ASYNC,
        "source": SkillSource.ADMIN,
    }
    if risk_level is not None:
        kwargs["risk_level"] = risk_level
    return ResolvedSkill(**kwargs)


def _agent() -> ResolvedAgent:
    return ResolvedAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="hi")


def _model() -> ResolvedModel:
    return ResolvedModel(
        id=uuid.uuid4(),
        revision=1,
        model_id="gpt-test",
        base_url="https://example.invalid",
    )


def _workspace() -> WorkspaceRef:
    return WorkspaceRef(tenant_id="t1", user_id=uuid.uuid4(), agent_id=uuid.uuid4())


# ---------------------------------------------------------------------------
# ResolvedSkill / v3 _skill_entry / v4 SnapshotSkill
# ---------------------------------------------------------------------------


def test_resolved_skill_risk_level_defaults_high_and_validates() -> None:
    assert _skill(None).risk_level == "high"  # 旧数据/缺省 fail-safe
    assert _skill("normal").risk_level == "normal"
    assert _skill("high").risk_level == "high"
    with pytest.raises(ValidationError):
        _skill("banana")


def test_v3_task_snapshot_skill_entry_propagates_risk_level() -> None:
    for risk_level, expected in (("high", "high"), ("normal", "normal")):
        snapshot = build_task_snapshot(
            agent=_agent(),
            model=_model(),
            skill=_skill(risk_level),
            workspace=_workspace(),
        )
        skill_entry = snapshot["skills"][0]
        assert skill_entry["risk_level"] == expected


def test_v4_snapshot_skill_risk_level_default_and_validation() -> None:
    base: dict[str, Any] = {
        "skill_id": uuid.uuid4(),
        "key": "s1",
        "artifact_id": uuid.uuid4(),
        "version": "1.0.0",
        "checksum": "sha256:" + "0" * 64,
        "storage_key": "skills/s1",
        "source": "ADMIN",
        "execution_mode": "ASYNC",
    }
    assert SnapshotSkill(**base).risk_level == "high"  # 旧快照缺省 fail-safe
    assert SnapshotSkill(**base, risk_level="normal").risk_level == "normal"
    with pytest.raises(ValidationError):
        SnapshotSkill(**base, risk_level="banana")


def test_worker_snapshot_skills_propagates_risk_level() -> None:
    materials = SimpleNamespace(skills=[_skill("normal"), _skill("high")])
    skills = _snapshot_skills(materials, workspace={"tenant_id": "t1"})  # type: ignore[arg-type]
    assert [skill.risk_level for skill in skills] == ["normal", "high"]


# ---------------------------------------------------------------------------
# policy["adjudication"] 冻结段（v2）
# ---------------------------------------------------------------------------


def test_frozen_payload_has_schema_version_and_domain_modes_without_enabled() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.OBSERVE,
        mode_skill=DomainMode.HIGH_RISK_ONLY,
        mode_chat=DomainMode.OFF,
        on_unavailable=OnUnavailable.REQUIRE_HUMAN,
    )
    payload = settings.frozen_payload()
    assert payload["schema_version"] == ADJUDICATION_POLICY_SCHEMA_VERSION
    assert "enabled" not in payload
    assert payload["mode_skill"] == "HIGH_RISK_ONLY"
    assert payload["mode_chat"] == "OFF"
    assert payload["mode_task"] is None
    assert payload["mode_egress"] is None
    assert payload["on_unavailable"] == "REQUIRE_HUMAN"


def test_run_policy_freeze_round_trips_into_settings() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.ENFORCE,
        mode_skill=DomainMode.HIGH_RISK_ONLY,
        mode_task=DomainMode.OFF,
    )
    policy = snapshot_policy(adjudication=settings)
    section = policy["adjudication"]
    assert section["schema_version"] == ADJUDICATION_POLICY_SCHEMA_VERSION
    assert "enabled" not in section
    restored = adjudication_settings_of(policy)
    assert restored is not None
    assert restored.mode is AdjudicationMode.ENFORCE
    assert restored.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    assert restored.effective_mode("task") is DomainMode.OFF
    assert restored.effective_mode("chat") is DomainMode.ENFORCE


def test_old_adjudication_section_without_domain_modes_inherits_global_and_unknown_is_enforce() -> None:
    settings = AdjudicationSettings.parse(
        {"adjudication_mode": "OBSERVE", "mode_skill": "banana", "schema_version": 1}
    )
    assert settings.effective_mode("skill") is DomainMode.ENFORCE  # 未知档位 fail-safe
    assert settings.effective_mode("chat") is DomainMode.OBSERVE  # 缺省继承全局
