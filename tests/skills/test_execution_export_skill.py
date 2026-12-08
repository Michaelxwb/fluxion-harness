from pathlib import Path

from muad_skill_sdk.skill_package import SkillPackage, declared_entrypoint

SKILL = Path(__file__).resolve().parents[2] / "skills/execution-export"


def test_execution_export_is_instruction_only() -> None:
    package = SkillPackage.load(SKILL)

    assert package.manifest.name == "execution-export"
    assert package.manifest.platforms == ()
    assert package.manifest.invocation_contract is None
    assert package.scripts() == ()
    assert declared_entrypoint(SKILL) is None


def test_execution_export_instructions_point_to_both_tools() -> None:
    package = SkillPackage.load(SKILL)

    assert "export_execution_record" in package.instructions
    assert "export_skill_package" in package.instructions
    assert "outcome=failed" in package.instructions
    assert "read_skill_resource" in package.instructions
    assert "Console" in package.instructions
    assert "不要用 `get_task` 预检" in package.instructions
