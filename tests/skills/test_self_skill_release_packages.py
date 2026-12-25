"""TASK-014 (C04): system Skill release packages and deterministic rebuild."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from muad_console_platform.infrastructure.skill_validator import validated_package
from muad_skill_sdk.skill_package import SkillPackage

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "skills"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "self_skill_release"
RELEASES = {"self-skill-creator": "0.1.13", "self-skill-review": "0.1.14"}
ROLLBACK_FIXTURES = {
    "self-skill-creator": FIXTURES / "self-skill-creator-0.1.7.zip",
    "self-skill-review": FIXTURES / "self-skill-review-0.1.7.zip",
}
EXCLUDED_DIRS = {
    "__MACOSX", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv", "node_modules"
}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}


def _source_files(directory: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(directory)
        if any(part in EXCLUDED_DIRS for part in relative.parts):
            continue
        if path.name == ".DS_Store" or path.suffix in EXCLUDED_SUFFIXES:
            continue
        files[relative.as_posix()] = path.read_bytes()
    return files


def _zip_files(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        assert names == sorted(names), "zip entries must be sorted deterministically"
        for info in archive.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
        return {name: archive.read(name) for name in names}


def _build_release(tmp_path: Path, *names: str) -> dict[str, bytes]:
    root = tmp_path / "skills"
    root.mkdir(parents=True)
    shutil.copy2(SKILLS / "package.sh", root / "package.sh")
    for name in names:
        shutil.copytree(SKILLS / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    completed = subprocess.run(
        ["bash", str(root / "package.sh"), *names],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return {name: (root / f"{name}.zip").read_bytes() for name in names}


def test_release_versions_are_bumped_and_other_packages_untouched() -> None:
    for name in RELEASES:
        manifest = json.loads((SKILLS / name / "muad.skill.json").read_text(encoding="utf-8"))
        assert manifest["version"] == RELEASES[name]
        assert SkillPackage.load(SKILLS / name).manifest.version == RELEASES[name]
    upload = json.loads((SKILLS / "self-skill-upload" / "muad.skill.json").read_text(encoding="utf-8"))
    assert upload["version"] == "0.1.3", "self-skill-upload must not be bumped or rebuilt"


def test_rebuilt_zips_match_source_and_are_deterministic(tmp_path: Path) -> None:
    first = _build_release(tmp_path / "first", *RELEASES)
    second = _build_release(tmp_path / "second", *RELEASES)
    assert first == second, "same source must produce identical zip bytes"
    for name in RELEASES:
        source = _source_files(SKILLS / name)
        archive = _zip_files(first[name])
        assert archive == source, f"{name}.zip differs from source files"
        with validated_package(first[name]) as validated:
            assert validated.manifest.name == name
            assert validated.manifest.version == RELEASES[name]

    upload_build = _build_release(tmp_path / "upload", "self-skill-upload")
    upload_zip = SKILLS / "self-skill-upload.zip"
    if upload_zip.is_file():
        assert upload_zip.read_bytes() == upload_build["self-skill-upload"]


def test_rollback_copies_remain_valid_0_1_7_packages(tmp_path: Path) -> None:
    new_builds = _build_release(tmp_path, *RELEASES)
    for name, fixture in ROLLBACK_FIXTURES.items():
        assert fixture.is_file(), f"缺少受版本控制的 0.1.7 回滚资产：{fixture}"
        data = fixture.read_bytes()
        with validated_package(data) as validated:
            assert validated.manifest.name == name
            assert validated.manifest.version == "0.1.7"
        assert new_builds[name] != data, f"{name} must not overwrite the 0.1.7 rollback archive"


@pytest.mark.parametrize("name", RELEASES)
def test_new_release_carries_the_c03_contract_updates(name: str, tmp_path: Path) -> None:
    data = _build_release(tmp_path, name)[name]
    files = _zip_files(data)
    if name == "self-skill-creator":
        assert "失败信封与 CLI 解析失败统一" in files["SKILL.md"].decode("utf-8")
        assert "INVALID_ARGUMENTS" in files["references/invocation-contract.md"].decode("utf-8")
    else:
        assert "SS-R015" in files["references/rules.md"].decode("utf-8")
        assert "SS-R015" in files["scripts/check.py"].decode("utf-8")
