"""RULE-D7 高危 skill 强制沙箱（TASK-008）。

高危 skill 只允许 bwrap 隔离；dev-unsafe / disabled / 无 runner 一律失败，
不得回落宿主；normal skill 沿用既有 dev-unsafe（仅 ENV=dev）行为。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from muad_agent_core.sandbox import (
    DevUnsafeRunner,
    DisabledRunner,
    SandboxResult,
)
from muad_agent_core.skill import (
    SandboxedSkillExecutor,
    SkillExecutionError,
    SkillExecutionRequest,
    SkillExecutionStatus,
)
from muad_agent_worker.worker.executor import SkillTaskExecutor, TaskExecutionError

pytestmark = pytest.mark.unit


def _package(root: Path, body: str) -> Path:
    scripts = root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    (scripts / "main.py").write_text(body, encoding="utf-8")
    return root


def _request(root: Path, **kwargs: object) -> SkillExecutionRequest:
    values: dict[str, object] = {
        "ready_dir": root,
        "input": {"question": "hello"},
        "timeout_sec": 10.0,
        "source": "USER",
    }
    values.update(kwargs)
    return SkillExecutionRequest(**values)  # type: ignore[arg-type]


class _BwrapStubRunner:
    name = "bwrap"

    async def run(self, _spec: object) -> SandboxResult:
        return SandboxResult(0, "isolated-ok\n", "", 1)


def test_request_risk_defaults_and_normalizes() -> None:
    root = Path(".")
    # 缺省也必须是 high（fail-safe）：调用方漏传时不能静默降级成 normal。
    assert _request(root).risk_level == "high"
    assert _request(root, risk_level="normal").risk_level == "normal"
    assert _request(root, risk_level="high").risk_level == "high"
    assert _request(root, risk_level="HIGH").risk_level == "high"
    # 缺失/非法值按 high（fail-safe，A 维度）。
    assert _request(root, risk_level="weird").risk_level == "high"


async def test_high_risk_rejected_on_dev_unsafe_without_host_fallback(tmp_path: Path) -> None:
    marker = tmp_path / "host-marker.txt"
    root = _package(
        tmp_path / "skill",
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
    )
    executor = SandboxedSkillExecutor(runner=DevUnsafeRunner(), dev_unsafe=True)

    with pytest.raises(SkillExecutionError) as caught:
        await executor.execute(_request(root, risk_level="high"))

    assert caught.value.code == "SANDBOX_UNAVAILABLE"
    assert "bwrap" in caught.value.message
    assert not marker.exists()


async def test_high_risk_rejected_on_disabled_runner(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill", "print('unused')\n")
    executor = SandboxedSkillExecutor(runner=DisabledRunner())

    with pytest.raises(SkillExecutionError) as caught:
        await executor.execute(_request(root, risk_level="high"))

    assert caught.value.code == "SANDBOX_UNAVAILABLE"


@pytest.mark.skipif(sys.platform != "linux", reason="sandbox mount spec 为 POSIX；Linux CI/acceptance 覆盖")
async def test_normal_skill_still_runs_on_dev_unsafe(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill", "print('normal-ok')\n")
    executor = SandboxedSkillExecutor(runner=DevUnsafeRunner(), dev_unsafe=True)

    result = await executor.execute(_request(root, risk_level="normal"))

    assert result.status is SkillExecutionStatus.SUCCEEDED
    assert "normal-ok" in result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="sandbox mount spec 为 POSIX；Linux CI/acceptance 覆盖")
async def test_high_risk_allowed_with_bwrap_runner(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill", "print('unused')\n")
    executor = SandboxedSkillExecutor(runner=_BwrapStubRunner())  # type: ignore[arg-type]

    result = await executor.execute(_request(root, risk_level="high"))

    assert result.status is SkillExecutionStatus.SUCCEEDED
    assert "isolated-ok" in result.stdout


def test_worker_rejects_high_risk_outside_bwrap_mode() -> None:
    executor = SkillTaskExecutor(
        resolver=object(),  # type: ignore[arg-type]
        settings=type("S", (), {"sandbox_mode": "dev-unsafe"})(),  # type: ignore[arg-type]
    )
    with pytest.raises(TaskExecutionError) as caught:
        executor._require_isolation_for_high_risk({"key": "demo", "risk_level": "high"})
    assert caught.value.code == "SANDBOX_UNAVAILABLE"
    assert caught.value.retryable is False

    # 缺失 risk_level 同样按 high fail-safe 拒绝。
    with pytest.raises(TaskExecutionError):
        executor._require_isolation_for_high_risk({"key": "demo"})

    # normal skill 在 dev-unsafe 下沿用既有行为（由执行器 runner 决定）。
    executor._require_isolation_for_high_risk({"key": "demo", "risk_level": "normal"})

    bwrap_executor = SkillTaskExecutor(
        resolver=object(),  # type: ignore[arg-type]
        settings=type("S", (), {"sandbox_mode": "bwrap"})(),  # type: ignore[arg-type]
    )
    # bwrap 模式下 worker 门禁放行，隔离由执行器 runner 保证。
    bwrap_executor._require_isolation_for_high_risk({"key": "demo", "risk_level": "high"})
