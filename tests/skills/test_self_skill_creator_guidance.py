"""Self-skill-creator's default executable template must require an invocation contract."""

from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2] / "skills" / "self-skill-creator"


def test_default_executable_skill_template_declares_the_contract() -> None:
    skill_md = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert "默认可执行 Skill 必须写 `invocation_contract`" in skill_md
    assert "不要**省略 `invocation_contract`" in skill_md
    assert "跨调用状态、缓存、原始响应、过程 JSON 写 `SKILL_DATA_DIR" in skill_md
    assert "每个文件都是用户要拿到的最终结果" in skill_md

    template = (SKILL_ROOT / "references" / "skill-md.md").read_text(encoding="utf-8")
    assert "\ninvocation_contract:" in template
    assert "# invocation_contract:" not in template
    assert "必须写 `invocation_contract`" in template


def test_creator_requires_clarification_before_probing_other_skills() -> None:
    skill_md = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "## 开始前门禁" in skill_md
    for needle in (
        "ask_user",
        "其他业务 Skill",
        "同类业务 Skill",
        "session-manager",
        "唯一例外",
        "skill_draft",
        "action=`import`",
        "定时任务",
        "不要猜测",
        "❌ 反例",
        "✅ 正例",
    ):
        assert needle in skill_md, f"门禁说明缺少关键词：{needle}"


def test_platform_skill_fork_imports_the_effective_package_directly() -> None:
    skill_md = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "skill_draft`（action=`import`" in skill_md
    assert "skill_key=" in skill_md
    assert "不要用 `read_skill_resource` 逐个读文件重建" in skill_md
    assert "只读文本" in skill_md
    assert "不需要 `execution-export` 授权" in skill_md


def test_contract_reference_explains_the_import_gate() -> None:
    reference = (SKILL_ROOT / "references" / "invocation-contract.md").read_text(
        encoding="utf-8"
    )
    assert "默认必须写契约" in reference
    assert "导入/激活会强制校验" in reference


def test_language_guidance_allows_supported_assets_but_requires_python_for_network() -> None:
    skill_md = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "网络/业务请求必须用 Python" in skill_md
    assert ".html/.css/.js/.mjs/.cjs" in skill_md
    assert "统一使用 **Python**" not in skill_md
    assert "不要生成非 Python 脚本" not in skill_md
    assert "scripts/render.mjs" in skill_md
    assert "无需 Python 包装" in skill_md
    assert "仅本次可见" in skill_md
