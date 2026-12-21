"""Runtime 侧 ``skill_draft_shell`` 装配：Settings → Console 客户端 → 沙箱草稿 Shell。"""

from __future__ import annotations

from typing import Any

from muad_agent_core.sandbox import (
    SandboxRunner,
    build_sandbox_runner_from_settings,
    sandbox_limits_from_settings,
)
from muad_agent_core.skill.draft_shell import DraftShellRequest, DraftShellRunner
from muad_agent_tools.ports import SkillCatalogPort
from muad_common import SharedSettings, process_settings
from muad_platform_sdk.skill_access import SkillPlatformContext

from ..infrastructure.db import get_session_factory
from ..infrastructure.draft_test_workspace import SqlDraftTestWorkspaceStore
from ..infrastructure.workspace_store import SessionFactoryProvider
from .draft_import import ArtifactPackageReader
from .draft_tools import SkillDraftTools
from .skill_draft_client import ConsoleDraftShellClient, ConsoleSkillDraftClient
from .workspace_shell import build_workspace_store


def build_draft_shell_runner(
    settings: SharedSettings | None = None,
    *,
    client: ConsoleDraftShellClient | None = None,
    session_factory_provider: SessionFactoryProvider = get_session_factory,
) -> DraftShellRunner:
    resolved = settings or process_settings()
    console = client or ConsoleDraftShellClient(
        resolved.console_platform_url,
        service_token=resolved.internal_service_token,
    )

    def runner_factory() -> SandboxRunner:
        return build_sandbox_runner_from_settings(resolved)

    def platform_context(
        request: DraftShellRequest, platform_keys: tuple[str, ...]
    ) -> SkillPlatformContext | None:
        if not request.run_id:
            raise ValueError("draft shell platform access requires a run identity")
        return SkillPlatformContext(
            tenant_id=request.tenant_id,
            actor_user_id=request.owner_user_id,
            execution_id=request.run_id,
            execution_type="RUN",
            platform_keys=tuple(platform_keys),
            console_url=resolved.console_platform_url,
            redis_url=resolved.redis_url,
            redis_mode=resolved.redis_mode,
            redis_cluster_seeds=resolved.redis_cluster_seeds,
            service_token=resolved.internal_service_token,
        )

    return DraftShellRunner(
        store=console,
        workspaces=SqlDraftTestWorkspaceStore(
            build_workspace_store(resolved, session_factory_provider=session_factory_provider),
            session_factory_provider,
            occupancy_client=console,
        ),
        runner_factory=runner_factory,
        max_file_bytes=resolved.skill_draft_file_max_bytes,
        max_total_bytes=resolved.skill_draft_quota_mib * 1024 * 1024,
        max_files=resolved.skill_draft_file_limit,
        output_limit_bytes=resolved.sandbox_output_limit_bytes,
        sandbox_limits=sandbox_limits_from_settings(resolved),
        platform_context_factory=platform_context,
    )


def build_draft_tools(
    settings: SharedSettings | None = None,
    *,
    context: Any,
    client: ConsoleSkillDraftClient | None = None,
    packages: ArtifactPackageReader | None = None,
    catalog: SkillCatalogPort | None = None,
    session_factory_provider: SessionFactoryProvider = get_session_factory,
) -> SkillDraftTools:
    """草稿 CRUD/校验/提交工具的装配点；身份来自 Run 上下文。

    `packages` 是导入用的附件读取器：Artifact 行按 Run 上下文（租户 + 归属本人）取，
    字节从共享制品卷读，与 `read_attachment` 同一口径。
    """
    resolved = settings or process_settings()
    draft_client = client or ConsoleSkillDraftClient(
        resolved.console_platform_url,
        service_token=resolved.internal_service_token,
    )
    reader = packages or ArtifactPackageReader(
        session_factory_provider, resolved.artifact_root
    )
    return SkillDraftTools(draft_client, context, packages=reader, catalog=catalog)


__all__ = ["build_draft_shell_runner", "build_draft_tools"]
