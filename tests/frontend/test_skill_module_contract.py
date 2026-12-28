"""[S-05][E-05][RULE-ui-001][RULE-front-001][RULE-i18n-001] Skill 列表/导入前端契约测试。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "apps/console-platform/frontend/src/modules/skill-management"
LOCALES = ROOT / "apps/console-platform/frontend/src/locales"


def _source(name: str) -> str:
    return (MODULE / name).read_text(encoding="utf-8")


def test_skill_page_uses_common_components_and_layout() -> None:
    """[RULE-ui-001] 左上操作 + 右上搜索筛选 + RemoteTable + 右下分页；主展示字段打开详情。"""
    source = _source("SkillPage.tsx")
    for component in ("ModuleToolbar", "RemoteTable", "PageHeader", "EmptyState", "DateTimeText"):
        assert component in source
    assert 'data-testid="import-skill"' in source
    # 主展示字段（name）作为详情入口
    assert "setDetail(record)" in source
    # 操作在 actions slot、搜索筛选在 search slot
    assert "actions={" in source and "search={" in source


def test_skill_page_no_direct_http() -> None:
    """[RULE-front-001] 组件不裸用 axios/fetch，仅经 services 层。"""
    for name in ("SkillPage.tsx", "SkillImportModal.tsx", "SkillDetailSideSheet.tsx"):
        source = _source(name)
        assert "axios" not in source
        assert "fetch(" not in source
        assert "from './services/skills'" in source or "from './services/" in source


def test_skill_page_error_state_and_race_guards() -> None:
    source = _source("SkillPage.tsx")
    assert "ErrorState" in source
    assert "requestSeq" in source
    assert "keywordInput" in source and "onEnterPress" in source
    assert "CopyableText" in source
    assert "newRequestId" in _source("services/skills.ts")
    assert "crypto.randomUUID" not in _source("services/skills.ts")


def test_skill_import_modal_contract() -> None:
    """[S-05][E-05] 导入 Modal：ZIP 预检 + 具体校验原因 + 失败保留 Modal。"""
    source = _source("SkillImportModal.tsx")
    assert "FormModal" in source
    assert "accept=\".zip\"" in source
    assert "SKILL_ZIP_LIMIT_BYTES" in source
    # 失败保留 Modal：catch 后不调用 onSaved/onCancel
    assert "props.onSaved(saved)" in source
    assert "Idempotency-Key" in _source("services/skills.ts")
    # 失败原因持久展示在 Modal 内（Banner），不依赖转瞬即逝的全局 Toast
    assert "<Banner" in source and "formError" in source
    assert "skillImportErrorDetail" in source
    assert "errorTip: 'never'" in source
    assert "SKILL_MD_MISSING" in source
    assert "SECRET_DETECTED" not in source
    assert "secretDetected" not in source


def test_skill_list_has_delete_action_with_confirmation() -> None:
    """对象删除放在主列表，二次确认展示解绑影响；删除走 services 层并关闭已删除对象的详情。"""
    page = _source("SkillPage.tsx")
    service = _source("services/skills.ts")
    confirm = _source("SkillDeleteConfirm.tsx")
    assert "SkillDeleteConfirm" in page
    assert "listAllSkillAgents" in page
    assert "skill.delete.title" in confirm
    assert "delete-skill-${record.key}" in page
    assert "deleteSkill" in service and "/skills/${id}`" in service
    assert "detail?.id === deleteTarget.id" in page
    assert "errorTip: 'never'" not in page, "删除失败统一在确认弹窗内展示，不再做页面私有 Toast"


def test_skill_copy_uses_navigator_clipboard() -> None:
    source = _source("SkillPage.tsx")
    assert "CopyableText display={value} full={value}" in source
    shared = ROOT / "apps/console-platform/frontend/src/components/common/CopyButton.tsx"
    assert "navigator.clipboard.writeText(value)" in shared.read_text(encoding="utf-8")


def test_skill_i18n_keys_bilingual() -> None:
    """[RULE-i18n-001] zh-CN/en-US 词条齐备。"""
    import json

    zh = json.loads((LOCALES / "zh-CN.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en-US.json").read_text(encoding="utf-8"))
    required = [
        "skill.title",
        "skill.import.action",
        "skill.columns.currentVersion",
        "skill.columns.platforms",
        "skill.platforms.undeclared",
        "skill.platforms.hint",
        "skill.columns.agentCount",
        "skill.columns.userCount",
        "skill.columns.userScope",
        "skill.scope.all",
        "skill.scope.selected",
        "skill.actions.delete",
        "skill.confirmDelete",
        "skill.import.error.skillMdMissing",
        "skill.import.error.fileTypeUnsupported",
        "skill.import.error.manifestInvalid",
    ]
    for key in required:
        assert key in zh, f"zh-CN 缺 {key}"
        assert key in en, f"en-US 缺 {key}"
    assert "skill.import.error.secretDetected" not in zh
    assert "skill.import.error.secretDetected" not in en
    assert zh["skill.columns.agentCount"] == "使用 Agent 数"
    assert zh["skill.columns.userCount"] == "指定用户数"


def test_skill_route_registered() -> None:
    app = (ROOT / "apps/console-platform/frontend/src/App.tsx").read_text(encoding="utf-8")
    assert '<Route path="skills" element={<SkillPage />} />' in app


def test_skill_module_i18n_keys_complete() -> None:
    """[RULE-i18n-001] 模块内所有静态 t('key') 必须在 zh-CN/en-US 同时存在。"""
    import json
    import re

    keys: set[str] = set()
    for path in MODULE.rglob("*.tsx"):
        keys |= set(re.findall(r"(?<![A-Za-z_])t\(\s*'([^']+)'", path.read_text(encoding="utf-8")))
    static_keys = {key for key in keys if "${" not in key}
    assert static_keys, "未解析到任何 i18n key"
    for locale in ("zh-CN", "en-US"):
        data = json.loads((LOCALES / f"{locale}.json").read_text(encoding="utf-8"))
        missing = sorted(key for key in static_keys if key not in data)
        assert not missing, f"{locale} 缺少词条: {missing}"


def test_skill_zip_selection_is_manual_and_full_width() -> None:
    """Selected packages must not pretend to upload, or truncate their names."""
    source = _source("SkillImportModal.tsx")
    assert 'uploadTrigger="custom"' in source
    assert "customRequest=" not in source
    assert 'className="skill-import-upload"' in source
    css = (ROOT / "apps/console-platform/frontend/src/styles/app.css").read_text()
    import re

    def rule(selector: str) -> str:
        match = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", css)
        assert match is not None, selector
        return match.group(1)

    card = rule(".skill-import-upload .semi-upload-file-card")
    assert "width: 100%" in card and "height: auto" in card
    name = rule(".skill-import-upload .semi-upload-file-card-info-name")
    assert "white-space: normal" in name and "overflow-wrap: anywhere" in name


def test_skill_row_action_labels_and_delete_color() -> None:
    import json

    zh = json.loads((LOCALES / "zh-CN.json").read_text(encoding="utf-8"))
    assert zh["skill.scope.changeAction"] == "编辑"
    assert zh["skill.artifact.importNew"] == "更新"
    assert '<Button\n                      type="danger"' in _source("SkillPage.tsx")
    assert "type: 'danger'" in _source("SkillDeleteConfirm.tsx")
