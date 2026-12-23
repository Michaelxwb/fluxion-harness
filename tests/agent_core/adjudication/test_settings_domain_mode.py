"""TASK-001：域档位、effective_mode、单一 Resolver、删除 enabled 与配置校验。"""

from __future__ import annotations

import pytest
from muad_agent_core.adjudication import resolver as resolver_mod
from muad_agent_core.adjudication.resolver import AdjudicationConfigResolver
from muad_agent_core.adjudication.settings import (
    AdjudicationConfigError,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    DomainMode,
    settle,
)


def test_defaults_inherit_global_mode() -> None:
    settings = AdjudicationSettings()
    for domain in ("skill", "chat", "task", "egress"):
        assert settings.effective_mode(domain) is DomainMode.ENFORCE
    assert settings.effective_mode() is DomainMode.ENFORCE
    assert not hasattr(settings, "enabled")


def test_domain_explicit_overrides_global() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.OBSERVE,
        mode_skill=DomainMode.HIGH_RISK_ONLY,
        mode_chat=DomainMode.ENFORCE,
    )
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    assert settings.effective_mode("chat") is DomainMode.ENFORCE
    assert settings.effective_mode("task") is DomainMode.OBSERVE
    assert settings.effective_mode("egress") is DomainMode.OBSERVE


def test_validate_allows_high_risk_only_on_skill() -> None:
    AdjudicationSettings(mode_skill=DomainMode.HIGH_RISK_ONLY).validate()
    AdjudicationSettings(mode=AdjudicationMode.ENFORCE).validate()


@pytest.mark.parametrize("field", ["mode_chat", "mode_task", "mode_egress"])
def test_validate_rejects_high_risk_only_on_non_skill(field: str) -> None:
    settings = AdjudicationSettings(**{field: DomainMode.HIGH_RISK_ONLY})
    with pytest.raises(AdjudicationConfigError):
        settings.validate()


def test_parse_inherits_missing_domain_and_falls_back_unknown_to_enforce() -> None:
    settings = AdjudicationSettings.parse(
        {
            "adjudication_mode": "OBSERVE",
            "mode_skill": "HIGH_RISK_ONLY",
            "mode_chat": "banana",
            "schema_version": 1,
        }
    )
    assert settings.mode is AdjudicationMode.OBSERVE
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    # 未知档位值 → ENFORCE（fail-safe）
    assert settings.effective_mode("chat") is DomainMode.ENFORCE
    # 缺域档位 → 继承全局
    assert settings.effective_mode("task") is DomainMode.OBSERVE
    assert settings.effective_mode("egress") is DomainMode.OBSERVE


def test_global_off_is_master_switch_over_domain_modes() -> None:
    settings = AdjudicationSettings.parse(
        {"adjudication_mode": "OFF", "mode_skill": "HIGH_RISK_ONLY", "mode_chat": "ENFORCE"}
    )
    assert settings.mode is AdjudicationMode.OFF
    assert settings.effective_mode("skill") is DomainMode.OFF
    assert settings.effective_mode("chat") is DomainMode.OFF


def test_from_env_reads_domain_modes_and_has_no_enabled() -> None:
    settings = AdjudicationSettings.from_env(
        {
            "MUAD_ADJUDICATION_MODE": "OBSERVE",
            "MUAD_ADJUDICATION_MODE_SKILL": "HIGH_RISK_ONLY",
            "MUAD_ADJUDICATION_MODE_TASK": "OFF",
            "MUAD_ADJUDICATION_ENABLED": "0",
        }
    )
    assert settings.mode is AdjudicationMode.OBSERVE
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    assert settings.effective_mode("task") is DomainMode.OFF
    assert settings.effective_mode("chat") is DomainMode.OBSERVE
    assert not hasattr(settings, "enabled")


def test_resolver_prefers_frozen_then_env_and_validates() -> None:
    frozen = {"adjudication_mode": "OFF", "mode_skill": "HIGH_RISK_ONLY"}
    resolved = AdjudicationConfigResolver.resolve(frozen, env={"MUAD_ADJUDICATION_MODE": "ENFORCE"})
    assert resolved.mode is AdjudicationMode.OFF
    # 全局 OFF 是总闸：快照里显式 mode_skill 也被压成 OFF。
    assert resolved.effective_mode("skill") is DomainMode.OFF

    from_env = AdjudicationConfigResolver.resolve(None, env={"MUAD_ADJUDICATION_MODE": "OBSERVE"})
    assert from_env.mode is AdjudicationMode.OBSERVE

    with pytest.raises(AdjudicationConfigError):
        AdjudicationConfigResolver.resolve(None, env={"MUAD_ADJUDICATION_MODE_CHAT": "HIGH_RISK_ONLY"})


def test_settle_off_without_enabled_field_still_executes_unreviewed() -> None:
    action = settle(DomainMode.OFF, BackendOutcome.BLOCK)
    assert action.value == "EXECUTE_UNREVIEWED"


def test_resolver_module_exported() -> None:
    assert resolver_mod.AdjudicationConfigResolver is AdjudicationConfigResolver


def test_so_timeout_seconds_from_env_and_frozen_payload() -> None:
    settings = AdjudicationSettings.from_env(
        {"MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS": "25"}
    )

    assert settings.so_timeout_seconds == 25.0
    payload = settings.frozen_payload()
    assert payload["adjudication_so_timeout_seconds"] == 25.0
    assert AdjudicationSettings.parse(payload).so_timeout_seconds == 25.0


def test_so_timeout_seconds_defaults_and_ignores_invalid_values() -> None:
    assert AdjudicationSettings().so_timeout_seconds == 20.0
    for raw in ("abc", "0", "-1"):
        settings = AdjudicationSettings.from_env(
            {"MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS": raw}
        )
        assert settings.so_timeout_seconds == 20.0


def test_from_env_unconfigured_stays_off_like_before_upgrade() -> None:
    """未配置任何档位键＝尚未接入审核：全局与各域都 OFF，升级后行为与接入前一致。"""
    settings = AdjudicationSettings.from_env({})
    assert settings.mode is AdjudicationMode.OFF
    assert settings.mode_skill is None
    for domain in ("chat", "skill", "task", "egress"):
        assert settings.effective_mode(domain) is DomainMode.OFF, domain


def test_from_env_explicit_global_mode_inherits_for_unset_domains() -> None:
    """只设全局 MODE=ENFORCE 时，skill 域必须继承 ENFORCE，而不是静默降成 HIGH_RISK_ONLY。"""
    settings = AdjudicationSettings.from_env({"MUAD_ADJUDICATION_MODE": "ENFORCE"})
    assert settings.mode is AdjudicationMode.ENFORCE
    assert settings.mode_skill is None
    assert settings.effective_mode("skill") is DomainMode.ENFORCE


def test_from_env_explicit_domain_still_wins_when_global_set() -> None:
    settings = AdjudicationSettings.from_env(
        {
            "MUAD_ADJUDICATION_MODE": "ENFORCE",
            "MUAD_ADJUDICATION_MODE_SKILL": "HIGH_RISK_ONLY",
        }
    )
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY


def test_from_env_path_keys_only_do_not_enable_audit() -> None:
    """只配通路键（BACKEND/SO_PATH）不是开启审核：必须显式写档位键才开审。"""
    settings = AdjudicationSettings.from_env(
        {
            "MUAD_ADJUDICATION_BACKEND": "so",
            "MUAD_ADJUDICATION_SO_PATH": "/app/lib/libmuad_adjudicate.so",
        }
    )
    assert settings.mode is AdjudicationMode.OFF
    assert settings.mode_skill is None
    assert settings.effective_mode("skill") is DomainMode.OFF


def test_from_env_skill_switch_alone_enables_only_skill_domain() -> None:
    """只写 MODE_SKILL=HIGH_RISK_ONLY：skill 审高危，其它域继承全局 OBSERVE。"""
    settings = AdjudicationSettings.from_env(
        {"MUAD_ADJUDICATION_MODE_SKILL": "HIGH_RISK_ONLY"}
    )
    assert settings.mode is AdjudicationMode.OBSERVE
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    for domain in ("chat", "task", "egress"):
        assert settings.effective_mode(domain) is DomainMode.OBSERVE, domain


def test_from_env_invalid_global_mode_fails_closed_to_enforce() -> None:
    """F15：配置了但非法的 MODE（大小写/拼写错误）不能静默回落 OBSERVE，按最严 ENFORCE。"""
    settings = AdjudicationSettings.from_env({"MUAD_ADJUDICATION_MODE": "enforce"})
    assert settings.mode is AdjudicationMode.ENFORCE
    # skill 域继承到全局 ENFORCE，而不是部署默认的 HIGH_RISK_ONLY。
    assert settings.effective_mode("skill") is DomainMode.ENFORCE


def test_from_env_empty_global_mode_fails_closed_to_enforce() -> None:
    """F15：显式空串同样视为非法配置，fail-closed。"""
    settings = AdjudicationSettings.from_env({"MUAD_ADJUDICATION_MODE": ""})
    assert settings.mode is AdjudicationMode.ENFORCE
