"""Skill 产物登记：SKILL 任务与 Agentic Skill 工具共用同一套事实。

只登记、不投递。成功终态由 `task_message_outbox` 统一读取 `OUTPUT` artifact 并发送。
"""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path

from muad_agent_core.skill import SkillExecutionResult, assess_skill_outputs
from muad_contracts import ArtifactPurpose
from muad_logging import get_logger

from ..application.agentic.outputs import RegisteredSkillOutput
from ..infrastructure.models.task import TaskExecution
from ..infrastructure.task_artifact_client import TaskArtifactClient, TaskArtifactError
from ..metrics import record_output_registration

logger = get_logger(__name__)


async def register_skill_outputs(
    artifacts: TaskArtifactClient | None,
    task: TaskExecution,
    result: SkillExecutionResult,
    *,
    purpose: ArtifactPurpose = "OUTPUT",
    failures: list[dict[str, str]] | None = None,
) -> tuple[RegisteredSkillOutput, ...]:
    """把 `SKILL_OUTPUT_DIR` 的文件登记为 Task-owned artifact。

    登记资格统一来自共享 `assess_skill_outputs`；失败只降级、不回滚执行，
    返回已登记事实并把逐项失败写入诊断列表，供 Agentic 工具回投给模型。
    """
    if not result.outputs:
        return ()
    total_bytes = sum(output.size for output in result.outputs)
    record_output_registration(
        "collect",
        "ok",
        amount=total_bytes,
        hash_bytes=total_bytes,
        logical_read_bytes=total_bytes,
    )
    trust_started = asyncio.get_running_loop().time()
    assessment = assess_skill_outputs(result)
    trust_duration = asyncio.get_running_loop().time() - trust_started
    if not assessment.registerable:
        record_output_registration(
            "trust",
            "failed",
            amount=total_bytes,
            duration_seconds=trust_duration,
        )
        reason = result.output_notice or assessment.reason
        logger.warning(
            "task_output_registration_rejected",
            extra={
                "task_id": str(task.id),
                "reason": assessment.reason,
                "output_notice": result.output_notice,
                "outputs": len(result.outputs),
            },
        )
        if failures is not None:
            failures.extend(
                {"relative_path": output.relative_path, "error_code": reason}
                for output in result.outputs
            )
        return ()
    record_output_registration(
        "trust",
        "ok",
        amount=total_bytes,
        duration_seconds=trust_duration,
    )
    if artifacts is None:
        record_output_registration("submit", "failed", amount=total_bytes)
        if failures is not None:
            failures.extend(
                {
                    "relative_path": output.relative_path,
                    "error_code": "OUTPUT_REGISTRATION_UNAVAILABLE",
                }
                for output in result.outputs
            )
        return ()

    registered: list[RegisteredSkillOutput] = []
    for output in result.outputs:
        if not output.path.is_file():
            record_output_registration("submit", "failed", amount=output.size)
            logger.warning(
                "task_output_missing",
                extra={"task_id": str(task.id), "relative_path": output.relative_path},
            )
            if failures is not None:
                failures.append(
                    {"relative_path": output.relative_path, "error_code": "OUTPUT_MISSING"}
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
            record_output_registration("submit", "ok", amount=output.size)
        except (OSError, TaskArtifactError) as exc:
            record_output_registration("submit", "failed", amount=output.size)
            error_code = str(getattr(exc, "code", type(exc).__name__))
            logger.warning(
                "task_output_registration_failed",
                extra={
                    "task_id": str(task.id),
                    "relative_path": output.relative_path,
                    "error_code": error_code,
                },
            )
            if failures is not None:
                failures.append(
                    {"relative_path": output.relative_path, "error_code": error_code}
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
