from pathlib import Path

import pytest
from muad_agent_core.skill import SkillManifest, SkillPackage, SkillPackageError
from muad_contracts import SkillExecutionMode
from muad_skill_sdk.skill_package import (
    MAX_DESCRIPTION_BYTES,
)
from muad_skill_sdk.skill_package import (
    SkillManifest as SdkSkillManifest,
)
from muad_skill_sdk.skill_package import (
    SkillPackage as SdkSkillPackage,
)
from muad_skill_sdk.skill_package import (
    SkillPackageError as SdkSkillPackageError,
)


def test_agent_core_reexports_skill_sdk_names() -> None:
    assert SkillPackage is SdkSkillPackage
    assert SkillManifest is SdkSkillManifest
    assert SkillPackageError is SdkSkillPackageError


def _write(root: Path, frontmatter: str, body: str = "# Skill") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")
    return root


def test_loads_manifest_from_frontmatter(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "policy-check",
        "name: policy-check\ndescription: checks policy\nexecution: async\nplatform_label: example-platform",
    )

    package = SkillPackage.load(root)

    assert package.manifest.name == "policy-check"
    assert package.manifest.description == "checks policy"
    assert package.manifest.execution is SkillExecutionMode.ASYNC
    assert package.manifest.platform_label == "example-platform"


def test_loads_invocation_contract_from_frontmatter(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "policy-check",
        "\n".join(
            [
                "name: policy-check",
                "description: checks policy",
                "invocation_contract:",
                "  version: 1",
                "  invocation: argv",
                "  schema:",
                "    type: object",
                "    properties:",
                "      company-id: {type: string}",
                "    required: [company-id]",
                "    additionalProperties: false",
            ]
        ),
    )

    contract = SkillPackage.load(root).manifest.invocation_contract

    assert contract is not None
    assert contract.invocation == "argv"
    assert contract.contract_schema["required"] == ["company-id"]


def test_invalid_invocation_contract_is_rejected(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "policy-check",
        "\n".join(
            [
                "name: policy-check",
                "description: checks policy",
                "invocation_contract:",
                "  invocation: later",
                "  schema:",
                "    type: object",
                "    properties: {}",
                "    additionalProperties: false",
            ]
        ),
    )

    with pytest.raises(SkillPackageError):
        SkillPackage.load(root)


def test_manifest_version_is_read_from_legacy_json(tmp_path: Path) -> None:
    root = _write(tmp_path / "skill", "name: demo\ndescription: demo skill")
    (root / "muad.skill.json").write_text('{"version": "2.3.4"}', encoding="utf-8")

    assert SkillPackage.load(root).manifest.version == "2.3.4"


def test_manifest_version_must_be_a_bounded_string(tmp_path: Path) -> None:
    root = _write(tmp_path / "skill", "name: demo\ndescription: demo skill")
    (root / "muad.skill.json").write_text('{"version": 12}', encoding="utf-8")

    with pytest.raises(SkillPackageError):
        SkillPackage.load(root)


def test_execution_defaults_to_sync_and_label_is_optional(tmp_path: Path) -> None:
    root = _write(tmp_path / "skill", "name: demo\ndescription: demo skill")

    manifest = SkillPackage.load(root).manifest

    assert manifest.execution is SkillExecutionMode.SYNC
    assert manifest.platform_label is None


def test_scripts_empty_without_scripts_dir(tmp_path: Path) -> None:
    root = _write(tmp_path / "skill", "name: demo\ndescription: demo")

    assert SkillPackage.load(root).scripts() == ()
    assert SkillPackage.load(root).resources() == ()


def test_multiline_description_is_rejected(tmp_path: Path) -> None:
    """多行 description 不是排版问题：它会被**逐字插进系统提示的目录行**。

    实测（2026-10-07）：`description: |` 后面跟一段任意文本，装配出的提示里就出现了伪造的
    `## 新规则` 段——而系统提示落在压缩的受保护前缀里，任何层都不会动它。
    """
    root = _write(tmp_path / "skill", "name: demo\ndescription: |\n  first\n  second")

    with pytest.raises(SkillPackageError, match="single line"):
        SkillPackage.load(root)


def test_multiline_name_and_platform_label_are_rejected(tmp_path: Path) -> None:
    """目录行里 `name` 与 `platform_label` 同样是插值字段，同样必须单行。"""
    named = _write(tmp_path / "a", 'name: "demo\\nx"\ndescription: demo')
    labelled = _write(tmp_path / "b", 'name: demo\ndescription: demo\nplatform_label: "x\\ny"')

    with pytest.raises(SkillPackageError, match="single line"):
        SkillPackage.load(named)
    with pytest.raises(SkillPackageError, match="single line"):
        SkillPackage.load(labelled)


def test_oversized_description_is_rejected(tmp_path: Path) -> None:
    """单条不能吃掉整个目录预算：在「超限丢整条」的规则下，一条超长描述会把其余全挤掉。"""
    root = _write(tmp_path / "skill", f"name: demo\ndescription: {'x' * (MAX_DESCRIPTION_BYTES + 1)}")

    with pytest.raises(SkillPackageError, match=f"{MAX_DESCRIPTION_BYTES} UTF-8 bytes"):
        SkillPackage.load(root)


def test_legacy_chinese_description_loads_without_editing_skill(tmp_path: Path) -> None:
    description = "监控指定客户的安全事件并按分类准备材料。" * 12
    assert 500 < len(description.encode("utf-8")) < MAX_DESCRIPTION_BYTES
    root = _write(tmp_path / "skill", f"name: monitor-mssp-events\ndescription: {description}")
    assert SkillPackage.load(root).manifest.description == description


def test_catalog_field_maxima_are_byte_based_and_inclusive(tmp_path: Path) -> None:
    """口径是 UTF-8 字节、边界是**严格大于**（`harness-skill` 的阈值规则）。"""
    exact = _write(tmp_path / "exact", f"name: demo\ndescription: {'x' * MAX_DESCRIPTION_BYTES}")
    assert SkillPackage.load(exact).manifest.description == "x" * MAX_DESCRIPTION_BYTES

    # 超出 UTF-8 字节上限，但字符数仍在上限内。
    characters = "说" * (MAX_DESCRIPTION_BYTES // 3 + 1)
    wide = _write(tmp_path / "wide", f"name: demo\ndescription: {characters}")
    assert len(characters) < MAX_DESCRIPTION_BYTES
    with pytest.raises(SkillPackageError):
        SkillPackage.load(wide)


def test_catalog_fields_are_stripped(tmp_path: Path) -> None:
    """前后空白不进目录行（`description: "  x  "` 会在提示词里留出诡异空档）。"""
    root = _write(tmp_path / "skill", 'name: "  demo  "\ndescription: "  checks policy  "')

    manifest = SkillPackage.load(root).manifest

    assert (manifest.name, manifest.description) == ("demo", "checks policy")


def _contract_frontmatter(*extra: str) -> str:
    return "\n".join(
        [
            "name: policy-check",
            "description: checks policy",
            "invocation_contract:",
            "  version: 1",
            "  invocation: argv",
            "  schema:",
            "    type: object",
            "    properties:",
            "      action: {type: string}",
            "      command: {type: string}",
            "    additionalProperties: false",
            "  action_field: action",
            *extra,
        ]
    )


def test_read_only_actions_are_normalised(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "policy-check",
        _contract_frontmatter("read_only_actions: [List, result, list]"),
    )

    package = SkillPackage.load(root)

    assert package.manifest.read_only_actions == ("list", "result")


def test_read_only_actions_require_invocation_contract(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "policy-check",
        "name: policy-check\ndescription: checks policy\nread_only_actions: [list]",
    )

    with pytest.raises(SkillPackageError, match="requires 'invocation_contract'"):
        SkillPackage.load(root)


def test_read_only_actions_reject_invalid_entries(tmp_path: Path) -> None:
    for raw in ("[1, list]", "list", "[' list']", "['']"):
        root = _write(
            tmp_path / f"policy-check-{abs(hash(raw))}",
            _contract_frontmatter(f"read_only_actions: {raw}"),
        )

        with pytest.raises(SkillPackageError, match="read_only_actions"):
            SkillPackage.load(root)

def test_legacy_metadata_read_only_actions_is_ignored(tmp_path: Path) -> None:
    """旧写法 metadata.read_only_actions 被有意丢弃：导入白名单不保留 metadata。"""
    root = _write(
        tmp_path / "legacy-ro",
        "\n".join(
            [
                "name: legacy-ro",
                "description: legacy read-only declaration",
                "metadata:",
                "  read_only_actions: [list]",
            ]
        ),
    )

    package = SkillPackage.load(root)

    assert package.manifest.read_only_actions == ()
