"""Agentic（定时任务）Skill 包定位：包装层、平铺、缺失与歧义。

缓存是 ZIP 原样解包。导入校验与 Runtime 用 `locate_package_root`，Worker 也必须用同一
规则；直接读 `<checksum>/SKILL.md` 会把「zip 一个文件夹」的包误判为缺失（生产事故：
定时任务 `load_skill` 抛 `[Errno 2]` → `TASK_NO_PROGRESS`）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from muad_agent_worker.application.agentic.suspension import AgenticSuspension
from muad_agent_worker.worker.agentic_skills import AgenticSkillTools
from muad_agent_worker.worker.executor import TaskExecutionError
from muad_contracts import SnapshotSkill

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_agentic_adapter import (
    ARTIFACT_ID,
    CHECKSUM,
    SKILL_ID,
    agentic_snapshot,
    insert_task,
)

pytestmark = pytest.mark.integration

SKILL_MD = """---
name: 病毒事件跟踪
description: 导出 MSSP 病毒事件跟踪表
---

# 病毒事件跟踪

按窗口导出事件跟踪表。
"""


class _Resolver:
    def __init__(self, root: Path) -> None:
        self.root = root

    async def ensure(self, *, artifact_id: str, storage_key: str, checksum: str) -> Path:
        return self.root


def _skill() -> SnapshotSkill:
    return SnapshotSkill(
        skill_id=SKILL_ID,
        key="report",
        artifact_id=ARTIFACT_ID,
        version="1.0.0",
        checksum=CHECKSUM,
        storage_key="skills/report.zip",
        source="ADMIN",
        risk_level="normal",
        execution_mode="ASYNC",
        frontmatter={"key": "report", "name": "报告", "description": "生成报告"},
    )


async def _tools(tenant: TenantContext, root: Path) -> AgenticSkillTools:
    task = await insert_task(tenant, agentic_snapshot())
    return AgenticSkillTools(
        task=task,
        resolver=_Resolver(root),  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        settings=tenant.settings,
        sessions=None,
        suspension=AgenticSuspension(execution_id=task.id),
        operations=None,
        workspace_store=None,
        create_async_child=False,
        skills={SKILL_ID: _skill()},
    )


def _package(root: Path, *members: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "READY").write_text("artifact_id=x\n", encoding="utf-8")
    for member in members:
        path = root / member
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SKILL_MD if path.name == "SKILL.md" else "body", encoding="utf-8")
    return root


async def test_wrapped_package_loads_and_reads_resources(
    tenant: TenantContext, tmp_path: Path
) -> None:
    root = _package(
        tmp_path / CHECKSUM.removeprefix("sha256:"),
        "virus-report/SKILL.md",
        "virus-report/references/fields.md",
    )
    tools = await _tools(tenant, root)

    payload = json.loads(await tools.load_skill("report"))
    resource = json.loads(
        await tools.read_skill_resource("report", "references/fields.md")
    )

    assert "按窗口导出事件跟踪表" in payload["instructions"]
    assert [item["path"] for item in payload["resources"]] == ["references/fields.md"]
    assert resource["content"] == "body"


async def test_flat_package_still_loads(tenant: TenantContext, tmp_path: Path) -> None:
    root = _package(tmp_path / CHECKSUM.removeprefix("sha256:"), "SKILL.md")
    tools = await _tools(tenant, root)

    payload = json.loads(await tools.load_skill("report"))

    assert "按窗口导出事件跟踪表" in payload["instructions"]


async def test_missing_skill_md_is_a_stable_package_error(
    tenant: TenantContext, tmp_path: Path
) -> None:
    root = _package(tmp_path / CHECKSUM.removeprefix("sha256:"))
    tools = await _tools(tenant, root)

    with pytest.raises(TaskExecutionError) as excinfo:
        await tools.load_skill("report")

    assert excinfo.value.code == "SKILL_PACKAGE_INVALID"


async def test_two_top_level_directories_are_ambiguous(
    tenant: TenantContext, tmp_path: Path
) -> None:
    root = _package(
        tmp_path / CHECKSUM.removeprefix("sha256:"),
        "first/SKILL.md",
        "second/SKILL.md",
    )
    tools = await _tools(tenant, root)

    with pytest.raises(TaskExecutionError) as excinfo:
        await tools.load_skill("report")

    assert excinfo.value.code == "SKILL_PACKAGE_INVALID"


async def test_resource_traversal_is_rejected_after_wrapping(
    tenant: TenantContext, tmp_path: Path
) -> None:
    root = _package(
        tmp_path / CHECKSUM.removeprefix("sha256:"), "virus-report/SKILL.md"
    )
    tools = await _tools(tenant, root)

    with pytest.raises(TaskExecutionError) as excinfo:
        await tools.read_skill_resource("report", "../../secret.txt")

    assert excinfo.value.code == "SKILL_RESOURCE_NOT_FOUND"


async def test_missing_cache_directory_is_artifact_unavailable(
    tenant: TenantContext, tmp_path: Path
) -> None:
    tools = await _tools(tenant, tmp_path / "gone")

    with pytest.raises(TaskExecutionError) as excinfo:
        await tools.load_skill("report")

    assert excinfo.value.code == "SKILL_ARTIFACT_UNAVAILABLE"
