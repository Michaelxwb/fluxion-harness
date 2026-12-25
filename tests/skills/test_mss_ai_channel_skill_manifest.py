"""mss-host-exec 版本控制清单必须声明 mss-ai-channel 平台绑定。"""

from __future__ import annotations

from pathlib import Path

from muad_skill_sdk.skill_package import SkillPackage

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "mss-host-exec"


def test_mss_host_exec_manifest_declares_mss_ai_channel() -> None:
    package = SkillPackage.load(SKILL)
    assert package.manifest.name == "mss-host-exec"
    assert package.manifest.version == "1.3.2"
    assert package.manifest.platforms == ("mss-ai-channel",)
