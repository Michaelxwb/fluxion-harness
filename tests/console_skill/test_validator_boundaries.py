"""[B-01~B-04][E-04] 导入校验器真实字节边界与 Secret 不泄露（unit/integration）。"""

from __future__ import annotations

import io
import random
import zipfile

import pytest
from muad_api import AppError
from muad_console_platform.infrastructure import skill_validator
from muad_skill_sdk.skill_resources import MAX_INSTRUCTION_BYTES

from console_skill.packages import demo_package, skill_md, zip_bytes


def test_import_preserves_platform_declaration() -> None:
    data = zip_bytes({"SKILL.md": "---\nname: demo\ndescription: demo\nplatforms: [mssp]\n---\n"})
    with skill_validator.validated_package(data) as package:
        assert package.frontmatter["platforms"] == ["mssp"]


def test_import_preserves_invocation_contract() -> None:
    data = zip_bytes(
        {
            "SKILL.md": "\n".join(
                [
                    "---",
                    "name: demo",
                    "description: demo",
                    "invocation_contract:",
                    "  version: 1",
                    "  invocation: argv",
                    "  schema:",
                    "    type: object",
                    "    properties:",
                    "      company-id: {type: string}",
                    "    required: [company-id]",
                    "    additionalProperties: false",
                    "---",
                    "",
                ]
            )
        }
    )

    with skill_validator.validated_package(data) as package:
        assert package.frontmatter["invocation_contract"] == {
            "version": 1,
            "invocation": "argv",
            # 归一化会补全未声明的可选字段（None 表示"未指定命令字段"），
            # 与 API 持久化/响应保持一致。
            "command_field": None,
            "action_field": None,
            "schema": {
                "type": "object",
                "properties": {"company-id": {"type": "string"}},
                "required": ["company-id"],
                "additionalProperties": False,
            },
        }


def test_import_preserves_read_only_actions() -> None:
    data = zip_bytes(
        {
            "SKILL.md": "\n".join(
                [
                    "---",
                    "name: demo",
                    "description: demo",
                    "invocation_contract:",
                    "  version: 1",
                    "  invocation: argv",
                    "  schema:",
                    "    type: object",
                    "    properties:",
                    "      action: {type: string}",
                    "    additionalProperties: false",
                    "  action_field: action",
                    "read_only_actions: [list, result]",
                    "---",
                    "",
                ]
            )
        }
    )

    with skill_validator.validated_package(data) as package:
        assert package.frontmatter["read_only_actions"] == ["list", "result"]


def test_import_drops_legacy_metadata_read_only_actions() -> None:
    data = zip_bytes(
        {
            "SKILL.md": "\n".join(
                [
                    "---",
                    "name: demo",
                    "description: demo",
                    "metadata:",
                    "  read_only_actions: [list]",
                    "---",
                    "",
                ]
            )
        }
    )

    with skill_validator.validated_package(data) as package:
        assert "read_only_actions" not in package.frontmatter


def test_import_rejects_invalid_invocation_contract() -> None:
    data = zip_bytes(
        {
            "SKILL.md": "\n".join(
                [
                    "---",
                    "name: demo",
                    "description: demo",
                    "invocation_contract:",
                    "  invocation: argv",
                    "  schema:",
                    "    type: object",
                    "    properties: {}",
                    "    additionalProperties: true",
                    "---",
                    "",
                ]
            )
        }
    )

    with pytest.raises(AppError) as error:
        with skill_validator.validated_package(data):
            pass
    assert error.value.code == "SKILL_PACKAGE_INVALID"
    assert error.value.data["reason"] == "MANIFEST_INVALID"


def test_import_preserves_legacy_manifest_platforms() -> None:
    data = zip_bytes(
        {"SKILL.md": skill_md(), "muad.skill.json": '{"platforms": ["mssp"]}'}
    )
    with skill_validator.validated_package(data) as package:
        assert package.frontmatter["platforms"] == ["mssp"]


@pytest.mark.parametrize("platforms", ["mssp", "[null]", "[' mssp']"])
def test_import_rejects_invalid_platform_declaration(platforms: str) -> None:
    data = zip_bytes({"SKILL.md": f"---\nname: demo\ndescription: demo\nplatforms: {platforms}\n---\n"})
    with pytest.raises(AppError), skill_validator.validated_package(data):
        pass


def _zip_deflated(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _zip_at_total_size(target: int) -> bytes:
    """构造总字节数恰为 target 的合法 zip（STORED 随机填充，大小可精确预测）。"""
    rng = random.Random(20260919)

    def build(pad_size: int) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("SKILL.md", skill_md(invocation="stdin"))
            archive.writestr("scripts/run.py", "print('run')\n")
            if pad_size:
                info = zipfile.ZipInfo("assets/pad.txt")
                info.compress_type = zipfile.ZIP_STORED
                archive.writestr(info, rng.randbytes(pad_size))
        return buffer.getvalue()

    constant = len(build(1)) - 1  # 头/目录开销与 pad 大小线性无关
    return build(target - constant)


def test_b01_zip_size_exact_boundary_pass_and_reject() -> None:
    """[B-01] zip 恰为 50MiB 通过；50MiB+1 拒绝（真实字节边界）。"""
    with skill_validator.validated_package(_zip_at_total_size(skill_validator.ZIP_BYTES_LIMIT)):
        pass  # 边界内通过
    with pytest.raises(AppError) as reject:
        oversized = _zip_at_total_size(skill_validator.ZIP_BYTES_LIMIT) + b"\x00"
        with skill_validator.validated_package(oversized):
            pass
    assert reject.value.code == "SKILL_PACKAGE_INVALID"
    assert reject.value.data["reason"] == "PACKAGE_TOO_LARGE"


def test_b02_unpacked_size_exact_boundary_pass_and_reject() -> None:
    """[B-02] 解压后恰为 200MiB 通过；200MiB+1 拒绝（deflate 零填充控制 zip 体积）。"""
    limit = skill_validator.UNPACKED_BYTES_LIMIT
    base = {
        "SKILL.md": skill_md(invocation="stdin").encode(),
        "scripts/run.py": b"print('run')\n",
    }
    base_size = len(base["SKILL.md"]) + len(base["scripts/run.py"])
    pad = b"\x00" * (limit - base_size)
    within = _zip_deflated({**base, "assets/blob.csv": pad})
    assert len(within) <= skill_validator.ZIP_BYTES_LIMIT
    with skill_validator.validated_package(within):
        pass  # 边界内通过

    pad_over = b"\x00" * (limit - base_size + 1)
    over = _zip_deflated({**base, "assets/blob.csv": pad_over})
    with pytest.raises(AppError) as reject:
        with skill_validator.validated_package(over):
            pass
    assert reject.value.code == "SKILL_PACKAGE_INVALID"
    assert reject.value.data["reason"] == "UNPACKED_TOO_LARGE"


def test_b03_entry_count_exact_boundary_pass_and_reject() -> None:
    """[B-03] 文件数恰为 2000 通过；2001 拒绝。"""
    limit = skill_validator.ENTRY_LIMIT
    for count, expect_ok in ((limit, True), (limit + 1, False)):
        files = {f"assets/file-{index}.txt": "x" for index in range(count - 2)}
        files["SKILL.md"] = skill_md(invocation="stdin")
        files["scripts/run.py"] = "print('run')\n"
        package = _zip_deflated({name: content.encode() for name, content in files.items()})
        if expect_ok:
            with skill_validator.validated_package(package):
                pass  # 边界内通过
        else:
            with pytest.raises(AppError) as reject:
                with skill_validator.validated_package(package):
                    pass
            assert reject.value.code == "SKILL_PACKAGE_INVALID"
            assert reject.value.data["reason"] == "TOO_MANY_FILES"


def test_b04_renamed_nested_archive_is_rejected_by_magic_bytes() -> None:
    """[B-04] 嵌套压缩包改名 .txt 仍被拒（按文件魔数判定，不只扩展名）。"""
    inner = demo_package(name="Inner")
    package = demo_package(extra_files={"assets/payload.txt": inner})
    with pytest.raises(AppError) as reject:
        with skill_validator.validated_package(package):
            pass
    assert reject.value.code == "SKILL_PACKAGE_INVALID"
    assert reject.value.data == {"reason": "NESTED_ARCHIVE", "path": "assets/payload.txt"}


def test_e04_business_secret_config_is_allowed_and_preserved() -> None:
    """[S-08][E-07] Skill 自带业务配置/密钥不被扫描拒绝，文件原样保留。"""
    secret = "AKIA" + "IOSFODNN7EXAMPLE"[:16]
    config = f'AWS_KEY = "{secret}"\napi_key = "{secret}"\n'
    package = demo_package(extra_files={"config/ti_source.json": config})
    with skill_validator.validated_package(package) as validated:
        assert "config/ti_source.json" in {item["path"] for item in validated.files}
    review = skill_validator.review_package(package)
    assert review.status != "error"
    assert all(check.code != "SECRET_SCAN" for check in review.checks)
    assert review.package is not None
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        assert archive.read("config/ti_source.json").decode("utf-8") == config


def test_review_falls_back_to_the_declared_manifest_entrypoint() -> None:
    """manifest 已声明 entrypoint 时不再误报「未指定默认脚本」，并校验该入口在包内。"""
    data = demo_package(
        extra_files={
            "muad.skill.json": '{"name": "Demo Skill", "author": "tester", "entrypoint": "scripts/run.py"}'
        }
    )
    review = skill_validator.review_package(data)
    entrypoint = next(check for check in review.checks if check.code == "ENTRYPOINT")
    assert entrypoint.status == "pass"
    assert entrypoint.path == "scripts/run.py"


def test_review_warns_only_when_nothing_declares_an_entrypoint() -> None:
    review = skill_validator.review_package(demo_package())
    entrypoint = next(check for check in review.checks if check.code == "ENTRYPOINT")
    assert entrypoint.status == "warn"


def test_import_rejects_oversized_skill_md() -> None:
    data = zip_bytes(
        {
            "SKILL.md": "---\nname: demo\ndescription: demo\n---\n"
            + "x" * (MAX_INSTRUCTION_BYTES + 1)
        }
    )
    with pytest.raises(AppError) as reject:
        with skill_validator.validated_package(data):
            pass
    assert reject.value.code == "SKILL_INSTRUCTIONS_TOO_LARGE"


@pytest.mark.parametrize("suffix", ["js", "cjs", "MJS", "py"])
def test_review_and_upload_freeze_exact_script(suffix: str) -> None:
    script = f"scripts/render.{suffix}"
    data = zip_bytes({
        "demo/SKILL.md": skill_md(invocation="stdin"),
        "demo/muad.skill.json": '{"entrypoint":"scripts/main.py"}',
        "demo/scripts/main.py": "",
        f"demo/{script}": "",
    })
    review = skill_validator.review_package(data, default_script=script)
    assert review.package and review.package.frontmatter["entrypoint"] == script
    with skill_validator.validated_package(data, default_script=script) as package:
        assert package.entrypoint == script
    for invalid in (f"render.{suffix}", "../scripts/main.py", "C:/scripts/main.py", "/scripts/main.py"):
        assert skill_validator.review_package(data, default_script=invalid).status == "error"


def test_no_fallback_for_missing_manifest_on_publish() -> None:
    data = zip_bytes({"SKILL.md": skill_md(invocation="stdin"), "scripts/main.py": "",
                      "muad.skill.json": '{"entrypoint":"scripts/missing.js"}'})
    assert skill_validator.review_package(data, default_script="scripts/main.py").status == "error"


def test_resource_only_contract_boundary() -> None:
    files = {"SKILL.md": "---\nname: demo\ndescription: demo\n---\n", "assets/render.js": ""}
    assert skill_validator.review_package(zip_bytes(files)).status != "error"
    explicit = skill_validator.review_package(zip_bytes(files), default_script="assets/render.js")
    assert explicit.status == "error"
    files["scripts/render.mjs"] = ""
    assert skill_validator.review_package(zip_bytes(files)).status == "error"
