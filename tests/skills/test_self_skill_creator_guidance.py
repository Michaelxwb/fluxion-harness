"""Self-skill-creator's default executable template must require an invocation contract."""

from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2] / "skills" / "self-skill-creator"


def test_default_executable_skill_template_declares_the_contract() -> None:
    skill_md = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert "默认可执行 Skill 必须写 `invocation_contract`" in skill_md
    assert "不要**省略 `invocation_contract`" in skill_md
    assert "跨调用状态、缓存、原始响应、过程 JSON 写 `SKILL_DATA_DIR" in skill_md
    assert "跑完后列出 `SKILL_OUTPUT_DIR`" in skill_md

    template = (SKILL_ROOT / "references" / "skill-md.md").read_text(encoding="utf-8")
    assert "\ninvocation_contract:" in template
    assert "# invocation_contract:" not in template
    assert "必须写 `invocation_contract`" in template


def test_contract_reference_explains_the_import_gate() -> None:
    reference = (SKILL_ROOT / "references" / "invocation-contract.md").read_text(
        encoding="utf-8"
    )
    assert "默认必须写契约" in reference
    assert "导入/激活会强制校验" in reference
