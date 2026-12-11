"""Skill 产物登记：SKILL 任务与 Agentic Skill 工具共用同一套事实。

只登记、不投递。成功终态由 `task_message_outbox` 统一读取 `OUTPUT` artifact 并发送。
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from muad_agent_core.skill import SkillExecutionResult, SkillExecutionStatus
from muad_contracts import ArtifactPurpose
from muad_logging import get_logger

from ..application.agentic.outputs import RegisteredSkillOutput
from ..infrastructure.models.task import TaskExecution
from ..infrastructure.task_artifact_client import TaskArtifactClient, TaskArtifactError

logger = get_logger(__name__)


async def register_skill_outputs(
    artifacts: TaskArtifactClient | None,
    task: TaskExecution,
    result: SkillExecutionResult,
    *,
    purpose: ArtifactPurpose = "OUTPUT",
) -> tuple[RegisteredSkillOutput, ...]:
    """把 `SKILL_OUTPUT_DIR` 的文件登记为 Task-owned artifact。

    登记失败只降级、不回滚执行；返回成功登记的事实，供 Agentic 工具回投给模型。
    """
    if artifacts is None or not result.outputs:
        return ()
    if result.status is not SkillExecutionStatus.SUCCEEDED:
        return ()

    registered: list[RegisteredSkillOutput] = []
    for output in result.outputs:
        if not output.path.is_file():
            logger.warning(
                "task_output_missing",
                extra={"task_id": str(task.id), "relative_path": output.relative_path},
            )
            continue
        media_type = mimetypes.guess_type(output.relative_path)[0] or "application/octet-stream"
        try:
            response = await artifacts.write_from_workspace(
                tenant_id=task.tenant_id,
                task_execution_id=task.id,
                origin="SKILL",
                relative_path=output.relative_path,
                media_type=media_type,
                size=output.size,
                checksum=output.checksum,
                attempt=task.attempt,
                lease_epoch=task.lease_epoch,
                purpose=purpose,
            )
        except (OSError, TaskArtifactError) as exc:
            logger.warning(
                "task_output_registration_failed",
                extra={
                    "task_id": str(task.id),
                    "relative_path": output.relative_path,
                    "error_code": getattr(exc, "code", type(exc).__name__),
                },
            )
            continue
        registered.append(
            RegisteredSkillOutput(
                artifact_id=response.artifact_id,
                relative_path=Path(output.relative_path).as_posix(),
                filename=Path(output.relative_path).name,
                media_type=media_type,
                size=output.size,
                checksum=response.checksum,
                version=int(response.version),
            )
        )
    return tuple(registered)
