"""TASK-010：Console 前端 skill 风险标记 UI 静态契约（FEAT-08a~d）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "apps/console-platform/frontend/src"
MODULE = SRC / "modules/skill-management"
LOCALES = SRC / "locales"

SKILLS_TS = MODULE / "services/skills.ts"
RISK_BADGE = MODULE / "RiskBadge.tsx"
RISK_EDIT = MODULE / "RiskEditAction.tsx"
IMPORT_MODAL = MODULE / "SkillImportModal.tsx"
PAGE = MODULE / "SkillPage.tsx"
DETAIL = MODULE / "SkillDetailSideSheet.tsx"

RISK_KEYS = (
    "skill.columns.risk",
    "skill.risk.label",
    "skill.risk.normal",
    "skill.risk.high",
    "skill.risk.importHint",
    "skill.risk.updated",
    "skill.risk.updateFailed",
)


def _read(path: Path) -> str:
    assert path.exists(), f"缺少前端文件：{path}"
    return path.read_text(encoding="utf-8")


def _locale(name: str) -> dict[str, str]:
    return json.loads(_read(LOCALES / f"{name}.json"))


def test_services_expose_risk_level_contract() -> None:
    source = _read(SKILLS_TS)
    assert "export type SkillRiskLevel = 'high' | 'normal'" in source
    assert re.search(r"risk_level\?:\s*SkillRiskLevel", source)
    assert re.search(r"updateSkill\([^)]*risk_level\?:\s*SkillRiskLevel", source)
    assert re.search(r"ImportSkillInput\s*\{[\s\S]*?risk_level\?:\s*SkillRiskLevel", source)
    assert "form.append('risk_level', input.risk_level)" in source


def test_risk_badge_falls_back_to_normal_and_uses_tags() -> None:
    source = _read(RISK_BADGE)
    assert "value === 'high' ? 'high' : 'normal'" in source
    assert "color={level === 'high' ? 'red' : 'grey'}" in source
    assert "t(`skill.risk.${level}`)" in source


def test_import_modal_offers_risk_select_defaulting_normal() -> None:
    source = _read(IMPORT_MODAL)
    assert 'field="risk_level"' in source
    assert 'initValue="normal"' in source
    assert "{ value: 'normal', label: t('skill.risk.normal') }" in source
    assert "{ value: 'high', label: t('skill.risk.high') }" in source
    assert "risk_level: values.risk_level ?? 'normal'" in source
    assert "risk_level: 'normal'" in source


def test_page_renders_risk_column() -> None:
    source = _read(PAGE)
    assert "import { RiskBadge } from './RiskBadge'" in source
    assert "t('skill.columns.risk')" in source
    assert "dataIndex: 'risk_level'" in source
    assert "<RiskBadge risk={value} />" in source


def test_detail_sheet_shows_and_edits_risk_with_refresh() -> None:
    source = _read(DETAIL)
    assert "RiskBadge" in source and "RiskEditAction" in source
    assert "t('skill.columns.risk')" in source
    assert "<RiskEditAction" in source and "onSkillMutated?.()" in source
    assert "<RiskBadge risk={detail.risk_level} />" in source


def test_risk_edit_action_has_states_and_copy() -> None:
    source = _read(RISK_EDIT)
    assert "updateSkill(props.skill.id, { risk_level: next })" in source
    assert "loading={saving}" in source and "disabled={saving}" in source
    assert "t('skill.risk.updated'" in source
    assert "t('skill.risk.updateFailed')" in source


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
def test_risk_locale_keys_present_and_non_empty(locale: str) -> None:
    data = _locale(locale)
    for key in RISK_KEYS:
        assert key in data, f"{locale} 缺少 {key}"
        assert str(data[key]).strip(), f"{locale} 的 {key} 为空"


def test_risk_locale_keys_match_between_locales() -> None:
    zh = {k for k in _locale("zh-CN") if k.startswith("skill.risk.") or k == "skill.columns.risk"}
    en = {k for k in _locale("en-US") if k.startswith("skill.risk.") or k == "skill.columns.risk"}
    assert zh == en
