from __future__ import annotations

import asyncio
import json
import mimetypes
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any, Protocol

from muad_agent_core.agent import AgentPolicy
from muad_agent_core.failures import SKILL_NOT_EFFECTIVE, skill_not_effective_message
from muad_agent_core.messages import agent_message
from muad_agent_core.prompt import PromptSkill, bounded_catalog, prompt_skill, render_skill_entry
from muad_agent_core.sandbox import (
    WORKSPACE_MOUNT,
    SandboxError,
    WorkspaceDeleting,
    WorkspaceError,
    WorkspaceLease,
    WorkspaceQuotaExceeded,
    WorkspaceShellRequest,
    WorkspaceShellRunner,
    WorkspaceStore,
    WorkspaceUnavailable,
)
from muad_agent_core.skill import (
    DraftShellError,
    DraftShellRequest,
    DraftShellRunner,
    OutputFile,
    OutputRegistrationRecord,
    OutputRegistrationReport,
    SkillExecutionError,
    SkillExecutionRequest,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillExecutor,
    apply_output_report,
    assess_skill_outputs,
    build_sandboxed_skill_executor,
    output_registration_report,
)
from muad_agent_core.skill.result_profiles import RESULT_INVALID
from muad_agent_core.skill.review_archive import review_target
from muad_agent_core.skill.sandboxed import frozen_script
from muad_agent_core.skill.selection import select_entry_script
from muad_agent_core.tools import (
    ArtifactRef,
    ArtifactRole,
    ExecutionOutcome,
    ToolAssembly,
    ToolCall,
    ToolCapability,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolRegistry,
    ToolResult,
    shell_outcome,
    skill_result_outcome,
)
from muad_agent_core.tools.outcome import (
    BusinessStatus,
    FailureLayer,
    tool_exception_outcome,
    visible_nul,
)
from muad_agent_core.tools.result import (
    completed_event,
    completed_from_result,
)
from muad_agent_tools.shared.execute import execute_definition, workspace_result
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache, SkillArtifactCacheError
from muad_common import SharedSettings, process_settings
from muad_contracts import (
    DEFAULT_TOOL_RETRY_SAFETY,
    CompletionMode,
    DeliveryRouteInput,
    ResolvedSkill,
    SkillExecutionMode,
    ToolRetrySafety,
    canonical_json,
)
from muad_contracts.egress_identity import egress_operation_key
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_contracts.skill_invocation import (
    validate_skill_argv,
)
from muad_contracts.skill_results import SkillResultProfile, frozen_skill_result_contract
from muad_logging import get_logger
from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.egress_attempt_audit import AttemptObserver
from muad_platform_sdk.egress_ipc import InvocationEgressBroker, PlatformBaseURLLoader
from muad_platform_sdk.host_egress_execution import HostEgressExecution
from muad_platform_sdk.shared_redis import MeteringUnavailable, SharedLimitExceeded
from muad_platform_sdk.skill_access import (
    PlatformSessionReport,
    SkillPlatformContext,
    collect_workspace_platform_sessions,
)
from muad_platform_sdk.workspace_access import workspace_scope
from muad_skill_sdk.skill_package import (
    SkillPackage,
    SkillPackageError,
    locate_package_root,
)
from muad_skill_sdk.skill_resources import (
    DEFAULT_CONTEXT_LINES,
    DEFAULT_SEARCH_HITS,
    MAX_CONTEXT_LINES,
    MAX_INLINE_SKILL_BYTES,
    MAX_RESOURCE_PAGE_LINES,
    MAX_SEARCH_HITS,
    RESOURCE_PAGE_BYTES,
    ResourceNotTextError,
    line_page,
    resource_index,
    search_literal,
)
from pydantic import JsonValue, ValidationError
from redis.exceptions import RedisClusterException, RedisError

from ..infrastructure.db import get_session_factory
from ..metrics import (
    NUL_REPLACEMENTS_TOTAL,
    SANDBOX_OUTPUT_LIMIT_METRIC,
    SANDBOX_TIMEOUT_METRIC,
    SKILL_EXECUTION_DURATION_SECONDS,
    SKILL_EXECUTION_METRIC,
    SKILL_LOAD_METRIC,
    SKILL_OUTPUT_PATH_INVALID_METRIC,
    SKILL_PRECOMPILE_METRIC,
    record_counter,
    record_latency,
    record_outcome,
)
from .async_tools.local_skill_wait import (
    LocalSkillFenceRejected,
    LocalSkillOwner,
    claim_local_skill_operation,
    interrupted_result,
    lock_local_output,
    persist_local_skill_trust,
)
from .attachments.output_service import RegistrationGuard
from .attachments.tool_results import preview_head_tail
from .draft_tools import SkillDraftTools
from .local_skill_supervisor import (
    LocalSkillCompletion,
    LocalSkillEntry,
    LocalSkillWaitConfig,
)
from .skill_invocation_guard import SkillContractError, guard_skill_invocation
from .task_client import TaskSubmissionContext
from .worker_errors import WorkerResponseError

LOAD_SKILL_TOOL = "load_skill"
READ_SKILL_RESOURCE_TOOL = "read_skill_resource"
SEARCH_SKILL_RESOURCE_TOOL = "search_skill_resource"
EXECUTE_SKILL_TOOL = "execute_skill"
SEARCH_SKILLS_TOOL = "search_skills"
EXECUTE_TOOL = "execute"
LOAD_SKILL_DESCRIPTION = (
    "Load a skill manifest, its SKILL.md instructions and a bounded resource index. "
    "Use read_skill_resource or search_skill_resource for references."
)
READ_SKILL_RESOURCE_TOOL_DESCRIPTION = (
    "Read a text file in a skill package by key and path, page by line. "
    "Each page is also capped by bytes, so a short file with long lines still comes back "
    "truncated. Continue with next_offset_line while truncated. "
    "To locate a specific field or function, prefer search_skill_resource over reading the "
    "whole file."
)
SEARCH_SKILL_RESOURCE_TOOL_DESCRIPTION = (
    "Literal search inside one skill package text resource; returns line hits with optional context."
)
# 工具描述写清何时用；省略 query 列出全部（2026-11-21：空 query 曾把 Run 首轮判死）。
SEARCH_SKILLS_DESCRIPTION = (
    "Search the available skills by keyword (matches key, name and description); "
    "omit query to list the catalog (bounded). The system prompt lists only the leading part "
    "of the catalog; use this to find any skill that is not listed there. Returns catalog "
    "entries, so a match can be passed straight to load_skill or execute target=skill."
)

SKILL_RESOURCE_NOT_FOUND = "SKILL_RESOURCE_NOT_FOUND"
SKILL_EXECUTION_FAILED = "SKILL_EXECUTION_FAILED"
BACKGROUND_SUBMIT_FAILED = "BACKGROUND_SUBMIT_FAILED"
_STRING_SCHEMA: Mapping[str, Any] = {"type": "string"}
_CATALOG_RESOURCE_KEY = "skills:catalog"
logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class WorkspaceShellContext:
    """``workspace_shell`` 的受信身份：只从 Run 上下文取，不接受模型参数。"""

    tenant_id: str
    user_id: str
    agent_id: str
    run_id: str
    quota_exempt: bool = False
    locale: str = "zh-CN"

    def __post_init__(self) -> None:
        for field_name in ("tenant_id", "user_id", "agent_id", "run_id"):
            if not str(getattr(self, field_name)).strip():
                raise ValueError(f"workspace shell {field_name} must not be empty")
        if not self.locale.strip():
            raise ValueError("workspace shell locale must not be empty")


@dataclass(frozen=True, slots=True)
class DraftShellContext:
    """``skill_draft_shell`` 的受信身份：tenant/owner 从 Run 上下文取，模型只能选 draft_id。"""

    tenant_id: str
    owner_user_id: str
    agent_id: str
    run_id: str

    def __post_init__(self) -> None:
        for field_name in ("tenant_id", "owner_user_id", "agent_id", "run_id"):
            if not str(getattr(self, field_name)).strip():
                raise ValueError(f"draft shell {field_name} must not be empty")


def _catalog_resource_key(arguments: Mapping[str, Any]) -> str:
    """技能目录是 Run 内不可变快照：所有检索读同一资源键（同键串行）。"""
    return _CATALOG_RESOURCE_KEY


def _skill_resource_key(arguments: Mapping[str, Any]) -> str | None:
    """资源读取按 skill_key 锁定：同技能读取串行（共享包缓存），异技能可重叠。"""
    key = arguments.get("skill_key")
    return f"skill:{key}" if isinstance(key, str) and key else None


class SkillToolError(ToolError):
    def __init__(
        self,
        code: str,
        message: str,
        detail: dict[str, object] | None = None,
        retryable: bool | None = None,
        platform_sessions: dict[str, object] | None = None,
        *,
        diagnostic: Mapping[str, object] | None = None,
        outcome_known: bool = True,
    ) -> None:
        super().__init__(
            code,
            message,
            detail=detail,
            retryable=retryable,
            platform_sessions=platform_sessions,
            diagnostic=diagnostic,
            outcome_known=outcome_known,
        )


def build_default_skill_cache(settings: SharedSettings | None = None) -> SkillArtifactCache:
    resolved = settings or process_settings()
    return SkillArtifactCache(
        NfsArtifactStore(resolved.artifact_root),
        resolved.skill_cache_root,
        on_precompile_status=lambda status: record_outcome(SKILL_PRECOMPILE_METRIC, status),
    )


class TaskSubmissionProtocol(Protocol):
    async def submit_task(
        self,
        context: TaskSubmissionContext,
        *,
        skill: ResolvedSkill,
        input_data: Mapping[str, Any],
        call_id: str,
        completion_mode: CompletionMode,
        retry_safety: ToolRetrySafety | None = None,
        argv: tuple[str, ...] = (),
    ) -> dict[str, JsonValue]: ...


class SkillOutputRegistrar(Protocol):
    async def register(self, output: OutputFile) -> str: ...


def default_skill_executor() -> SkillExecutor:
    """装配统一沙箱执行器；bwrap 在首次执行时才探测，服务启动不受宿主机影响。"""
    return build_sandboxed_skill_executor(process_settings())


def build_skill_registry(
    *,
    cache: SkillArtifactCache,
    skills: Sequence[ResolvedSkill],
    policy: AgentPolicy,
    task_client: TaskSubmissionProtocol | None = None,
    task_context: TaskSubmissionContext | None = None,
    platform_context: SkillPlatformContext | None = None,
    executor: SkillExecutor | None = None,
    workspace_dir: Path | None = None,
    execution_id: str | None = None,
    output_registrar: SkillOutputRegistrar | None = None,
    workspace_shell: WorkspaceShellRunner | None = None,
    workspace_shell_context: WorkspaceShellContext | None = None,
    workspace_store: WorkspaceStore | None = None,
    workspace_context: WorkspaceShellContext | None = None,
    draft_shell: DraftShellRunner | None = None,
    draft_shell_context: DraftShellContext | None = None,
    draft_tools: SkillDraftTools | None = None,
    egress: HostEgressExecution | None = None,
    trace_observer: AttemptObserver | None = None,
    load_platform_base_urls: PlatformBaseURLLoader | None = None,
    local_wait: LocalSkillWaitConfig | None = None,
) -> ToolRegistry:
    tool_set = SkillToolSet(
        cache=cache,
        skills=skills,
        timeout_sec=policy.deadline_ms / 1000.0,
        task_client=task_client,
        task_context=task_context,
        platform_context=platform_context,
        executor=executor,
        workspace_dir=workspace_dir,
        execution_id=execution_id,
        output_registrar=output_registrar,
        workspace_shell=workspace_shell,
        workspace_shell_context=workspace_shell_context,
        workspace_store=workspace_store,
        workspace_context=workspace_context,
        draft_shell=draft_shell,
        draft_shell_context=draft_shell_context,
        draft_tools=draft_tools,
        egress=egress,
        trace_observer=trace_observer,
        load_platform_base_urls=load_platform_base_urls,
        local_wait=local_wait,
    )
    return tool_set.registry()


class SkillToolSet:
    def __init__(
        self,
        *,
        cache: SkillArtifactCache,
        skills: Sequence[ResolvedSkill],
        timeout_sec: float,
        executor: SkillExecutor | None = None,
        task_client: TaskSubmissionProtocol | None = None,
        task_context: TaskSubmissionContext | None = None,
        platform_context: SkillPlatformContext | None = None,
        workspace_dir: Path | None = None,
        execution_id: str | None = None,
        output_registrar: SkillOutputRegistrar | None = None,
        workspace_shell: WorkspaceShellRunner | None = None,
        workspace_shell_context: WorkspaceShellContext | None = None,
        workspace_store: WorkspaceStore | None = None,
        workspace_context: WorkspaceShellContext | None = None,
        draft_shell: DraftShellRunner | None = None,
        draft_shell_context: DraftShellContext | None = None,
        draft_tools: SkillDraftTools | None = None,
        egress: HostEgressExecution | None = None,
        trace_observer: AttemptObserver | None = None,
        load_platform_base_urls: PlatformBaseURLLoader | None = None,
        async_retry_safety: ToolRetrySafety = DEFAULT_TOOL_RETRY_SAFETY,
        local_wait: LocalSkillWaitConfig | None = None,
    ) -> None:
        self._local_wait = local_wait
        self._egress = egress
        self._trace_observer = trace_observer
        self._load_platform_base_urls = load_platform_base_urls
        if platform_context is not None and platform_context.budget_scope is not None:
            raise ValueError("Runtime local budget scopes are unsupported; configure shared egress")
        self._cache = cache
        self._skills = {skill.key: skill for skill in skills}
        self._timeout_sec = timeout_sec
        self._executor = executor or default_skill_executor()
        self._ready_dirs: dict[str, Path] = {}
        self._packages: dict[str, SkillPackage] = {}
        self._task_client = task_client
        self._task_context = task_context
        self._platform_context = platform_context
        self._workspace_dir = workspace_dir
        self._execution_id = execution_id
        self._output_registrar = output_registrar
        self._workspace_shell = workspace_shell
        self._workspace_shell_context = workspace_shell_context
        self._workspace_store = workspace_store
        self._workspace_context = workspace_context
        self._draft_shell = draft_shell
        self._draft_shell_context = draft_shell_context
        self._draft_tools = draft_tools
        #: 高级/调试工具，默认不暴露给模型：Skill 用 execute_skill 单一入口。
        # ASYNC Skill 的 Owner 侧重试安全声明（design §3.6）：默认 NON_RETRYABLE——未声明即未知，
        # 未知不得自动重做外部副作用。声明同时落在 EXECUTE_SKILL_TOOL 定义与操作提交上。
        self._async_retry_safety = async_retry_safety

    def registry(self) -> ToolRegistry:
        registry = ToolRegistry()
        # workspace_shell 与技能目录无关：没有任何 Skill 的 Agent 也必须能执行一次性命令。
        if (self._workspace_shell is not None and self._workspace_shell_context is not None) or (
            self._draft_shell is not None and self._draft_shell_context is not None
        ) or self._skills:
            registry.register(self._execute_definition())
        # 草稿 Shell 同样与已生效技能无关：用户可以在还没有任何已批准 Skill 时调试草稿。
        # 草稿工具与已生效技能无关：用户可能在还没有任何已批准 Skill 时创建第一份草稿。
        if self._draft_tools is not None:
            for definition in self._draft_tools.definitions():
                registry.register(definition)
        if not self._skills:
            # 一个生效技能都没有时，这几个工具**全都无从调用**（key 从哪来？），目录段也是空的
            # —— 模型只能猜一个 key，白跑一轮换回 `SKILL_NOT_EFFECTIVE`。能力不存在就不提供工具。
            return registry
        for definition in self._definitions():
            registry.register(definition)
        assembly = ToolAssembly(registry)
        assembly.require(
            ToolCapability.SKILL_CATALOG,
            ToolCapability.SKILL_INSTRUCTIONS,
            ToolCapability.SKILL_RESOURCE,
            ToolCapability.SKILL_EXECUTE,
        )
        if self._workspace_shell is not None:
            assembly.require(ToolCapability.WORKSPACE)
        if self._draft_tools is not None:
            assembly.require(ToolCapability.DRAFT)
        return registry

    def _execute_write_targets(self, arguments: Mapping[str, Any]) -> frozenset[str]:
        """Resolve the resource family for the unified execute entry."""
        target = arguments.get("target")
        if target == "skill":
            key = arguments.get("skill_key")
            if not isinstance(key, str) or not key:
                return frozenset({"skill"})
            targets = {f"skill:{key}"}
            skill = self._skills.get(key)
            if skill is not None:
                targets.update(
                    f"platform:{platform_key}"
                    for platform_key in skill_platform_keys(skill.frontmatter)
                )
            return frozenset(targets)
        if target == "draft":
            draft_id = arguments.get("draft_id")
            return frozenset(
                {f"draft:{draft_id}" if isinstance(draft_id, str) and draft_id else "draft"}
            )
        if target == "workspace":
            return frozenset({"workspace"})
        return frozenset({"execute"})

    def _execute_definition(self) -> ToolDefinition:
        return execute_definition(
            skill=self.execute_skill if self._skills else None,
            draft=self.skill_draft_shell if self._draft_shell and self._draft_shell_context else None,
            workspace=self.workspace_shell
            if self._workspace_shell and self._workspace_shell_context
            else None,
            platforms=bool(self._platform_context and self._platform_context.service_token),
            write_targets=self._execute_write_targets,
            retry_safety=self._async_retry_safety,
        )

    async def load_skill(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        skill = self._require_skill(arguments)
        package = await self._package(skill)
        raw = package.instructions.encode("utf-8")
        resources, index_truncated = resource_index(package.root)
        data: dict[str, object] = {
            "manifest": _manifest_payload(package, skill.frontmatter),
            "instructions": raw[:MAX_INLINE_SKILL_BYTES].decode("utf-8", errors="ignore"),
            "resources": resources,
        }
        if len(raw) > MAX_INLINE_SKILL_BYTES or package.instructions_truncated:
            data["instructions_ref"] = {"skill_key": skill.key, "path": "SKILL.md"}
            data["instructions_truncated"] = True
            logger.info(
                "skill_instructions_truncated",
                extra={"skill_key": skill.key, "bytes": len(raw)},
            )
        if index_truncated:
            data["resource_index_truncated"] = True
        return ToolResult(json.dumps(data, ensure_ascii=False))

    async def read_skill_resource(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        skill = self._require_skill(arguments)
        relative = _require_string(arguments, "path")
        package = await self._package(skill)
        target = _resolve_resource(package.root, relative)
        offset_line = arguments.get("offset_line", 0)
        limit_lines = arguments.get("limit_lines", MAX_RESOURCE_PAGE_LINES)
        if type(offset_line) is not int or offset_line < 0:
            raise SkillToolError(
                "COMMON_VALIDATION_ERROR", "offset_line must be a non-negative integer."
            )
        if (
            type(limit_lines) is not int
            or limit_lines < 1
            or limit_lines > MAX_RESOURCE_PAGE_LINES
        ):
            raise SkillToolError(
                "COMMON_VALIDATION_ERROR",
                f"limit_lines must be in 1..{MAX_RESOURCE_PAGE_LINES}.",
            )
        try:
            content, next_line, truncated, total_lines = await asyncio.to_thread(
                line_page,
                target,
                offset_line=offset_line,
                limit_lines=limit_lines,
                byte_limit=RESOURCE_PAGE_BYTES,
            )
        except ResourceNotTextError as exc:
            raise SkillToolError(
                "SKILL_RESOURCE_NOT_TEXT",
                f"resource is not UTF-8 text: {relative}; "
                "copy the package instead of reading binary members",
            ) from exc
        except OSError as exc:
            raise SkillToolError(
                SKILL_RESOURCE_NOT_FOUND, f"resource is not readable: {relative}"
            ) from exc
        result: dict[str, object] = {
            "path": relative,
            "content": content,
            "next_offset_line": next_line,
            "truncated": truncated,
            "total_lines": total_lines,
        }
        return ToolResult(json.dumps(result, ensure_ascii=False))

    async def search_skill_resource(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        skill = self._require_skill(arguments)
        relative = _require_string(arguments, "path")
        query = _require_string(arguments, "query")
        max_hits = arguments.get("max_hits", DEFAULT_SEARCH_HITS)
        context_lines = arguments.get("context_lines", DEFAULT_CONTEXT_LINES)
        if type(max_hits) is not int or not 1 <= max_hits <= MAX_SEARCH_HITS:
            raise SkillToolError(
                "COMMON_VALIDATION_ERROR", f"max_hits must be in 1..{MAX_SEARCH_HITS}."
            )
        if type(context_lines) is not int or not 0 <= context_lines <= MAX_CONTEXT_LINES:
            raise SkillToolError(
                "COMMON_VALIDATION_ERROR",
                f"context_lines must be in 0..{MAX_CONTEXT_LINES}.",
            )
        package = await self._package(skill)
        target = _resolve_resource(package.root, relative)
        try:
            hits, truncated = await asyncio.to_thread(
                search_literal,
                target,
                query,
                max_hits=max_hits,
                context_lines=context_lines,
            )
        except ResourceNotTextError as exc:
            raise SkillToolError(
                "SKILL_RESOURCE_NOT_TEXT",
                f"resource is not UTF-8 text: {relative}",
            ) from exc
        except OSError as exc:
            raise SkillToolError(
                SKILL_RESOURCE_NOT_FOUND, f"resource is not readable: {relative}"
            ) from exc
        return ToolResult(
            json.dumps(
                {"path": relative, "query": query, "hits": hits, "truncated": truncated},
                ensure_ascii=False,
            )
        )

    async def execute_skill(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        skill = self._require_skill(arguments)
        input_data = _require_input(arguments)
        argv = _require_argv(arguments)
        if skill.execution_mode is SkillExecutionMode.ASYNC:
            if "timeout_sec" in arguments:
                raise SkillToolError(
                    ErrorCode.COMMON_VALIDATION_ERROR.value,
                    "async Skill does not accept timeout_sec; the Task deadline governs",
                )
            # ASYNC 的契约校验放在真正的执行边界 `reserve_operation`（创建 Operation/Task 前），
            # 这里不再重复一次；SYNC 才需要在本进程启动前校验。
            return await self._submit_background(skill, input_data, call.call_id, argv=argv)
        _guard_invocation(skill, input_data=input_data, argv=argv)
        package = await self._package(skill)
        return await self._execute(
            package.root,
            input_data,
            skill=skill,
            argv=argv,
            timeout_sec=self._call_timeout(arguments),
            call_id=call.call_id,
            tool_name=call.name,
        )

    async def search_skills(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """按关键词检索**本次 Run 的全部生效技能**，返回目录条目。

        存在的理由：目录有上限（`MAX_CATALOG_BYTES` / `MAX_CATALOG_ENTRIES`），装不下的技能模型
        看不见 key 就等于不存在。数据本来就在手上（`self._skills` 是全量），所以这里只是一次
        本地过滤——不查库、不新增端点。

        省略/空 `query` 等于列出全部（空词表的 AND 命中所有技能），同样受 `bounded_catalog`
        收口。用户问「我有哪些技能」时模型没有任何关键词可用，拒绝空查询只会把一次正常提问变成
        一次失败；非字符串查询则按可纠正的校验错误**返回**（不抛异常，避免被当成确定性失败）。
        """
        query = arguments.get("query")
        if query is None:
            query = ""
        if not isinstance(query, str):
            raise ToolError(
                ErrorCode.COMMON_VALIDATION_ERROR.value,
                "query must be a string",
                retryable=True,
            )
        terms = [term for term in query.casefold().split() if term]
        matches = tuple(skill for skill in self._catalog() if _matches(skill, terms))
        kept, dropped = bounded_catalog(matches)
        result: dict[str, Any] = {
            "total_matches": len(matches),
            "skills": [render_skill_entry(skill) for skill in kept],
        }
        if dropped:
            # 结果同样有上限：否则技能一多，"检索"只是把上下文膨胀从提示词搬进工具结果。
            result["truncated"] = True
            result["hint"] = "only the leading matches are shown; narrow the query"
        return ToolResult(json.dumps(result, ensure_ascii=False))

    async def workspace_shell(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """执行一次性 Shell；身份取自 Run 上下文，模型不能选择 tenant/user/agent。"""
        if "platforms" in arguments:
            return await self._workspace_shell_with_platforms(arguments, call_id=call.call_id)
        runner = self._workspace_shell
        context = self._workspace_shell_context
        if runner is None or context is None:
            raise SkillToolError("WORKSPACE_UNAVAILABLE", "workspace shell is not configured")
        try:
            command = _require_string(arguments, "command")
            cwd = arguments.get("cwd", WORKSPACE_MOUNT)
            if not isinstance(cwd, str) or not cwd.strip():
                raise SkillToolError(
                    ErrorCode.COMMON_VALIDATION_ERROR.value, "cwd must be a non-empty string"
                )
            timeout_sec = _optional_timeout(arguments, limit=self._timeout_sec)
            platform = self._workspace_session_context()
            result = await runner.run(
                WorkspaceShellRequest(
                    tenant_id=context.tenant_id,
                    user_id=context.user_id,
                    agent_id=context.agent_id,
                    execution_id=_workspace_execution_id(context.run_id, call.call_id),
                    command=command,
                    cwd=cwd.strip(),
                    timeout_sec=timeout_sec,
                    run_id=context.run_id,
                    platform_context=platform,
                    workspace_sessions=(
                        partial(self._list_workspace_sessions, platform, call.call_id)
                        if platform is not None and platform.service_token else None
                    ),
                    quota_exempt=context.quota_exempt,
                )
            )
        except SandboxError as exc:
            raise ToolError(
                exc.code, exc.message, outcome_known=not exc.started
            ) from exc
        except WorkspaceQuotaExceeded as exc:
            raise _workspace_quota_error(exc, context.locale) from exc
        except WorkspaceError as exc:
            raise ToolError(exc.code, exc.message) from exc
        except ValueError as exc:
            raise ToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, str(exc)) from exc
        return workspace_result(result, context.locale)

    def _workspace_session_context(self) -> SkillPlatformContext | None:
        if self._platform_context is None:
            return None
        return self._platform_context

    async def _list_workspace_sessions(
        self, platform: SkillPlatformContext, call_id: str,
    ) -> PlatformSessionReport:
        host = self._egress
        try:
            if host is not None:
                invocation = await host.host_invocation(
                    operation_key=egress_operation_key("TOOL_CALL", call_id), skill_key="workspace_shell",
                )
                platform = replace(
                    platform, transport_factory=lambda verify: host.transport(invocation, verify=verify),
                )
            return await collect_workspace_platform_sessions(platform)
        except MeteringUnavailable as exc:
            raise PlatformAuthError("EGRESS_METERING_UNAVAILABLE") from exc

    async def _workspace_shell_with_platforms(
        self, arguments: Mapping[str, Any], *, call_id: str
    ) -> ToolResult:
        """Run a command in the same workspace with explicitly selected platform sessions."""
        runner = self._workspace_shell
        context = self._workspace_shell_context
        platform = self._workspace_session_context()
        if runner is None or context is None or platform is None:
            raise ToolError("WORKSPACE_UNAVAILABLE", "platform workspace is not configured")
        try:
            selected = tuple(arguments["platforms"])
            platform = replace(platform, platform_keys=selected, authorize_selection=True)
            timeout_sec = _optional_timeout(arguments, limit=self._timeout_sec)
            platform, broker = await self._workspace_platform_scope(platform, call_id, timeout_sec)
            cwd = arguments.get("cwd", WORKSPACE_MOUNT)
            if not isinstance(cwd, str) or not cwd.strip():
                raise SkillToolError(
                    ErrorCode.COMMON_VALIDATION_ERROR.value, "cwd must be a non-empty string"
                )
            result = await runner.run(WorkspaceShellRequest(
                tenant_id=context.tenant_id, user_id=context.user_id, agent_id=context.agent_id,
                execution_id=_workspace_execution_id(context.run_id, call_id), run_id=context.run_id,
                command=_require_string(arguments, "command"), cwd=cwd.strip(),
                timeout_sec=timeout_sec,
                platform_context=platform, egress_broker=broker,
                quota_exempt=context.quota_exempt,
            ))
        except SandboxError as exc:
            raise ToolError(
                exc.code, exc.message, outcome_known=not exc.started,
            ) from exc
        except WorkspaceQuotaExceeded as exc:
            raise _workspace_quota_error(exc, context.locale) from exc
        except (WorkspaceError, SkillExecutionError) as exc:
            raise ToolError(exc.code, exc.message) from exc
        except PlatformAuthError as exc:
            failed = _failed_platform_keys(exc.platform_sessions)
            message = "platform session unavailable"
            if failed:
                message = f"{message}: {', '.join(failed)}"
            raise ToolError(
                exc.code,
                message,
                platform_sessions=exc.platform_sessions,
            ) from exc
        except SkillToolError:
            raise
        except (RedisError, RedisClusterException) as exc:
            raise ToolError(
                "PLATFORM_SESSION_STORE_UNAVAILABLE", "platform session store unavailable"
            ) from exc
        except MeteringUnavailable as exc:
            raise ToolError("EGRESS_METERING_UNAVAILABLE", "shared metering unavailable") from exc
        except SharedLimitExceeded as exc:
            code = "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED"
            raise ToolError(code, str(exc)) from exc
        except ValueError as exc:
            raise ToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, str(exc)) from exc
        return workspace_result(result, context.locale)

    async def _workspace_platform_scope(
        self, platform: SkillPlatformContext, call_id: str, timeout_sec: float,
    ) -> tuple[SkillPlatformContext, InvocationEgressBroker | None]:
        host = self._egress
        if host is None:
            return platform, self._trace_broker(timeout_sec)
        return await workspace_scope(platform, host, call_id, timeout_sec, self._load_platform_base_urls)

    def _trace_broker(self, timeout_sec: float) -> InvocationEgressBroker | None:
        if self._trace_observer is None:
            return None
        return InvocationEgressBroker.for_tracing(
            observe=self._trace_observer, deadline_seconds=timeout_sec,
            cleanup_seconds=process_settings().egress_cleanup_sec,
            load_platform_base_urls=self._load_platform_base_urls,
        )

    async def skill_draft_shell(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        """在当前用户当前草稿的副本中执行一条命令；身份取自 Run 上下文。"""
        runner = self._draft_shell
        context = self._draft_shell_context
        if runner is None or context is None:
            raise ToolError("COMMON_INTERNAL_ERROR", "draft shell is not configured")
        if "skill_key" in arguments:
            raise ToolError(
                ErrorCode.COMMON_VALIDATION_ERROR.value,
                "skill_key is not accepted by skill_draft_shell; pass draft_id",
            )
        try:
            result = await runner.run(
                _draft_shell_request(arguments, context, call.call_id, self._timeout_sec)
            )
        except DraftShellError as exc:
            error_payload: dict[str, Any] = {"error": {"code": exc.code, "message": exc.message}}
            if exc.retryable:
                error_payload["error"]["retryable"] = True
            if exc.result is not None:
                error_payload["stdout"] = exc.result.stdout
                error_payload["stderr"] = exc.result.stderr
                error_payload["exit_code"] = exc.result.exit_code
                error_payload["output_truncated"] = exc.result.output_truncated
            if exc.platform_sessions:
                error_payload["platform_sessions"] = exc.platform_sessions
            return ToolResult(
                content=json.dumps(error_payload, ensure_ascii=False),
                outcome=exc.outcome(),
            )
        except SkillToolError:
            raise
        except ValueError as exc:
            raise ToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, str(exc)) from exc
        payload: dict[str, Any] = {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "changed_files": list(result.changed_files),
            "revision": result.revision,
            "output_truncated": result.output_truncated,
        }
        if result.platform_sessions:
            payload["platform_sessions"] = result.platform_sessions
        return ToolResult(
            content=json.dumps(payload, ensure_ascii=False),
            outcome=shell_outcome(
                stdout=result.stdout,
                stderr=result.stderr,
                exit_code=result.exit_code,
                output_truncated=result.output_truncated,
            ),
        )

    def _catalog(self) -> tuple[PromptSkill, ...]:
        """全部生效技能 → 目录条目，顺序与提示词目录一致（`sort_order, key`）。"""
        return tuple(prompt_skill(skill) for skill in self._skills.values())

    def _definitions(self) -> tuple[ToolDefinition, ...]:
        return (
            ToolDefinition(
                name=SEARCH_SKILLS_TOOL,
                description=SEARCH_SKILLS_DESCRIPTION,
                input_schema=_input_schema({"query": _STRING_SCHEMA}, ()),
                effect=ToolEffect.READ,
                handler=self.search_skills,
                capabilities=frozenset({ToolCapability.SKILL_CATALOG}),
                # 内容投递：返回的目录条目就是要给模型读的，不得被大结果外置换成预览
                externalizable_result=False,
                # 只读过滤：目录来自不可变的 Run 内技能快照，同资源键的检索之间串行（同资源锁）。
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=_catalog_resource_key,
            ),
            ToolDefinition(
                name=LOAD_SKILL_TOOL,
                description=LOAD_SKILL_DESCRIPTION,
                input_schema=_input_schema({"skill_key": _STRING_SCHEMA}, ("skill_key",)),
                effect=ToolEffect.READ,
                handler=self.load_skill,
                capabilities=frozenset({ToolCapability.SKILL_INSTRUCTIONS}),
                # 内容投递：返回的 SKILL.md 正文**就是要给模型读的**，不得被大结果外置截成预览
                externalizable_result=False,
            ),
            ToolDefinition(
                name=READ_SKILL_RESOURCE_TOOL,
                description=READ_SKILL_RESOURCE_TOOL_DESCRIPTION,
                input_schema=_input_schema(
                    {
                        "skill_key": _STRING_SCHEMA, "path": _STRING_SCHEMA,
                        "offset_line": {"type": "integer", "minimum": 0},
                        "limit_lines": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_RESOURCE_PAGE_LINES,
                        },
                    },
                    ("skill_key", "path"),
                ),
                effect=ToolEffect.READ,
                handler=self.read_skill_resource,
                capabilities=frozenset({ToolCapability.SKILL_RESOURCE}),
                # 同上：references 正文同样属于内容投递
                externalizable_result=False,
                # 只读文件读取：按 skill_key 隔离资源锁（会写本工具的包缓存，异技能才可重叠）。
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=_skill_resource_key,
            ),
            ToolDefinition(
                name=SEARCH_SKILL_RESOURCE_TOOL,
                description=SEARCH_SKILL_RESOURCE_TOOL_DESCRIPTION,
                input_schema=_input_schema(
                    {
                        "skill_key": _STRING_SCHEMA,
                        "path": _STRING_SCHEMA,
                        "query": _STRING_SCHEMA,
                        "max_hits": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_HITS,
                        },
                        "context_lines": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": MAX_CONTEXT_LINES,
                        },
                    },
                    ("skill_key", "path", "query"),
                ),
                effect=ToolEffect.READ,
                handler=self.search_skill_resource,
                capabilities=frozenset({ToolCapability.SKILL_RESOURCE}),
                externalizable_result=False,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=_skill_resource_key,
            ),
        )

    def _require_skill(self, arguments: Mapping[str, Any]) -> ResolvedSkill:
        key = arguments.get("skill_key")
        if not isinstance(key, str) or not key.strip():
            raise SkillToolError(
                ErrorCode.COMMON_VALIDATION_ERROR.value,
                "skill_key must be a non-empty string",
            )
        normalized = key.strip()
        skill = self._skills.get(normalized)
        if skill is None:
            raise SkillToolError(
                SKILL_NOT_EFFECTIVE,
                skill_not_effective_message(normalized),
            )
        return skill

    async def _submit_background(
        self,
        skill: ResolvedSkill,
        input_data: Mapping[str, Any],
        call_id: str,
        *,
        argv: tuple[str, ...] = (),
    ) -> ToolResult:
        """ASYNC Skill 的 ExecutionRouter：固定 DETACH，只创建 Parent Task，不本地执行。"""
        if self._task_client is None or self._task_context is None:
            raise SkillToolError(BACKGROUND_SUBMIT_FAILED, "durable task submitter is unavailable")
        context = self._task_context
        route = await self._default_background_route(context)
        if route is not context.delivery_route:
            context = replace(context, delivery_route=route)
        try:
            submitted = await self._task_client.submit_task(
                context,
                skill=skill,
                input_data=input_data,
                call_id=call_id,
                completion_mode=CompletionMode.DETACH,
                retry_safety=self._async_retry_safety,
                argv=argv,
            )
        except WorkerResponseError as exc:
            raise SkillToolError(
                exc.code, exc.public_message, retryable=exc.retryable, outcome_known=exc.outcome_known,
            ) from exc
        except AppError as exc:
            known = exc.code in {ErrorCode.FORBIDDEN, ErrorCode.TOOL_OPERATION_CAPACITY_EXCEEDED}
            raise SkillToolError(
                BACKGROUND_SUBMIT_FAILED, exc.code, retryable=False, outcome_known=known,
            ) from exc
        return ToolResult(json.dumps(submitted, ensure_ascii=False))

    async def _default_background_route(
        self, context: TaskSubmissionContext
    ) -> DeliveryRouteInput | None:
        """Background task delivery follows the same default as schedules.

        A direct outbound conversation already carries its route; a web-entry
        background task has no outbound route, so use the user's bound identity.
        Notification is a platform decision, never a user choice.
        """
        current = context.delivery_route
        if current is not None and current.channel in OUTBOUND_CHANNELS:
            return current
        resolve = getattr(self._task_client, "list_delivery_targets", None)
        if resolve is None:
            return current
        try:
            data = await resolve(
                tenant_id=context.tenant_id,
                actor_user_id=context.actor_user_id,
                agent_id=context.agent.id,
                trace_id=context.trace_id,
            )
        except AppError:
            return current
        items = data.get("items") if isinstance(data, Mapping) else None
        if not isinstance(items, list):
            return current
        for item in items:
            if not isinstance(item, Mapping):
                continue
            route = item.get("route")
            if not isinstance(route, Mapping):
                continue
            try:
                parsed = DeliveryRouteInput.model_validate(route)
            except ValidationError:
                continue
            if parsed.channel in OUTBOUND_CHANNELS:
                return parsed
        return current

    def _call_timeout(self, arguments: Mapping[str, Any]) -> float:
        """一次 Skill 调用的超时：缺省用 Run 的策略预算；给了就取较小值（只能收紧，不能放宽）。"""
        try:
            return _optional_timeout(arguments, limit=self._timeout_sec)
        except ValueError as exc:
            raise SkillToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, str(exc)) from exc

    async def _ready_dir(self, skill: ResolvedSkill) -> Path:
        cached = self._ready_dirs.get(skill.key)
        if cached is not None:
            return cached
        try:
            ready_dir = await self._cache.ensure(
                artifact_id=str(skill.artifact_id),
                storage_key=skill.storage_key,
                checksum=skill.checksum,
            )
        except SkillArtifactCacheError as exc:
            record_outcome(SKILL_LOAD_METRIC, exc.code, {"skill": skill.key})
            raise SkillToolError(exc.code, str(exc)) from exc
        record_outcome(SKILL_LOAD_METRIC, "OK", {"skill": skill.key})
        self._ready_dirs[skill.key] = ready_dir
        return ready_dir

    async def _package(self, skill: ResolvedSkill) -> SkillPackage:
        cached = self._packages.get(skill.key)
        if cached is not None:
            return cached
        ready_dir = await self._ready_dir(skill)
        try:
            # 缓存目录是 zip **原样解包**的产物，可能带一层包装目录（zip 一个文件夹打的包，
            # 也是 macOS Finder 压缩的形状）。定位规则必须与导入校验侧共用同一实现，否则
            # 会出现「导入通过、运行时 missing SKILL.md」（2026-10-01 实测事故）。
            package_root, _ = locate_package_root(ready_dir)
            package = SkillPackage.load(package_root)
        except SkillPackageError as exc:
            raise SkillToolError(ErrorCode.SKILL_PACKAGE_INVALID.value, exc.message) from exc
        self._packages[skill.key] = package
        return package

    async def _execute(
        self,
        ready_dir: Path,
        input_data: Mapping[str, Any],
        *,
        skill: ResolvedSkill,
        call_id: str,
        argv: tuple[str, ...] = (),
        timeout_sec: float | None = None,
        tool_name: str = "execute",
    ) -> ToolResult:
        try:
            invocation_id = egress_operation_key("TOOL_CALL", call_id)
        except ValueError as exc:
            raise SkillToolError(
                "SKILL_CALL_ID_INVALID", "A persisted tool call identity is required"
            ) from exc
        if skill_platform_keys(skill.frontmatter) and self._platform_context is None:
            raise SkillToolError(
                "PLATFORM_CONTEXT_REQUIRED", "Platform Skill requires a trusted execution context"
            )
        # 一次工具调用 = 一个独立执行 id：同一 Run 内的多次 Skill 调用不得共用
        # outputs/<run_id>，否则后一次会把前一次留下的文件当成自己的输出。
        execution_id = (
            _workspace_execution_id(self._execution_id, call_id) if self._execution_id else uuid.uuid4().hex
        )
        lease = await self._acquire_execution_workspace(execution_id)
        handed_off = False
        workspace_dir = lease.workspace_dir if lease is not None else self._workspace_dir
        try:
            if self._local_wait is None:
                result = await self._run_executor(
                    ready_dir, input_data, skill=skill, argv=argv,
                    execution_id=execution_id, workspace_dir=workspace_dir,
                    invocation_id=invocation_id, timeout_sec=timeout_sec,
                )
                return await self._complete_inline(
                    result, skill=skill, call_id=call_id,
                    workspace_dir=workspace_dir, execution_id=execution_id,
                )
            cancel_event = asyncio.Event()
            started_at = monotonic()
            task = asyncio.create_task(
                self._run_executor(
                    ready_dir, input_data, skill=skill, argv=argv,
                    execution_id=execution_id, workspace_dir=workspace_dir,
                    invocation_id=invocation_id, timeout_sec=timeout_sec,
                    cancel_event=cancel_event,
                )
            )
            try:
                done, _ = await asyncio.wait(
                    {task}, timeout=self._local_wait.grace_sec
                )
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if task in done:
                result = await task
                return await self._complete_inline(
                    result, skill=skill, call_id=call_id,
                    workspace_dir=workspace_dir, execution_id=execution_id,
                )
            if self._local_wait.human_pending():
                return await self._stop_local_for_human_conflict(task, call_id=call_id)
            try:
                handed_off = await self._hand_off_local_wait(
                    task, cancel_event, started_at=started_at, skill=skill,
                    input_data=input_data, call_id=call_id, tool_name=tool_name, argv=argv,
                    timeout_sec=timeout_sec, execution_id=execution_id,
                    workspace_dir=workspace_dir, lease=lease,
                )
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if not handed_off:
                return await self._stop_local_for_human_conflict(task, call_id=call_id)
            return ToolResult(content="", deferred=True)
        finally:
            if lease is not None and not handed_off:
                await self._release_execution_workspace(lease)

    async def _stop_local_for_human_conflict(
        self, task: asyncio.Task[SkillExecutionResult], *, call_id: str
    ) -> ToolResult:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        message = (
            "A user or memory question is pending in this round; the local Skill "
            "was stopped before handoff and its side effects are unconfirmed."
        )
        return ToolResult(
            content=ToolError(
                "COMMON_CONFLICT", message, retryable=False, outcome_known=False
            ).content(),
            outcome=tool_exception_outcome(
                code="COMMON_CONFLICT",
                message=message,
                retryable=False,
                sent=True,
                outcome_known=False,
            ),
            call_id=call_id,
        )

    async def _complete_inline(
        self,
        result: SkillExecutionResult,
        *,
        skill: ResolvedSkill,
        call_id: str,
        workspace_dir: Path | None,
        execution_id: str,
    ) -> ToolResult:
        self._record_execution(skill, result)
        outputs = await self._register_outputs(
            result, workspace_dir=workspace_dir, execution_id=execution_id
        )
        return _skill_tool_result(result, outputs, call_id=call_id)

    async def _run_executor(
        self,
        ready_dir: Path,
        input_data: Mapping[str, Any],
        *,
        skill: ResolvedSkill,
        execution_id: str,
        workspace_dir: Path | None,
        invocation_id: str,
        argv: tuple[str, ...] = (),
        timeout_sec: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> SkillExecutionResult:
        try:
            deadline = self._timeout_sec if timeout_sec is None else timeout_sec
            broker, platform_context = await self._execution_egress(skill, invocation_id, deadline)
            request = SkillExecutionRequest(
                ready_dir=ready_dir,
                script=frozen_script(ready_dir, skill.frontmatter),
                input=input_data,
                argv=argv,
                timeout_sec=deadline,
                source=str(skill.source),
                workspace_dir=workspace_dir,
                execution_id=execution_id,
                risk_level=skill.risk_level,
                egress_broker=broker,
                platform_context=platform_context,
                cancel_event=cancel_event,
            )
            return await self._execute_result_contract(request, skill)
        except SkillExecutionError as exc:
            if exc.code in {"LOCAL_BUDGET_EXHAUSTED", RESULT_INVALID}:
                raise SkillToolError(
                    exc.code, exc.message, outcome_known=exc.outcome_known
                ) from exc
            raise SkillToolError(
                SKILL_EXECUTION_FAILED,
                exc.message,
                detail=exc.detail,
                retryable=exc.retryable,
                platform_sessions=exc.platform_sessions,
                outcome_known=exc.outcome_known,
            ) from exc
        except SharedLimitExceeded as exc:
            code = "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED"
            raise SkillToolError(code, str(exc)) from exc
        except MeteringUnavailable:
            raise SkillToolError("EGRESS_METERING_UNAVAILABLE", "shared metering unavailable") from None

    async def _hand_off_local_wait(
        self,
        task: asyncio.Task[SkillExecutionResult],
        cancel_event: asyncio.Event,
        *,
        started_at: float,
        skill: ResolvedSkill,
        input_data: Mapping[str, Any],
        call_id: str,
        tool_name: str,
        argv: tuple[str, ...],
        timeout_sec: float | None,
        execution_id: str,
        workspace_dir: Path | None,
        lease: WorkspaceLease | None,
    ) -> bool:
        config = self._local_wait
        assert config is not None
        if not config.suspension.try_reserve_local():
            return False
        try:
            return await self._hand_off_local_wait_reserved(
                task,
                cancel_event,
                started_at=started_at,
                skill=skill,
                input_data=input_data,
                call_id=call_id,
                tool_name=tool_name,
                argv=argv,
                timeout_sec=timeout_sec,
                execution_id=execution_id,
                workspace_dir=workspace_dir,
                lease=lease,
            )
        except BaseException:
            config.suspension.release_local()
            raise

    async def _hand_off_local_wait_reserved(
        self,
        task: asyncio.Task[SkillExecutionResult],
        cancel_event: asyncio.Event,
        *,
        started_at: float,
        skill: ResolvedSkill,
        input_data: Mapping[str, Any],
        call_id: str,
        tool_name: str,
        argv: tuple[str, ...],
        timeout_sec: float | None,
        execution_id: str,
        workspace_dir: Path | None,
        lease: WorkspaceLease | None,
    ) -> bool:
        config = self._local_wait
        assert config is not None
        workspace_relative_dir = f"outputs/{execution_id}"
        submission: dict[str, object] = {
            "schema_version": 1,
            "tool_call_id": call_id,
            "tool_name": tool_name,
            "skill_key": skill.key,
            "skill": skill.model_dump(mode="json"),
            "source": str(skill.source),
            "input": dict(input_data),
            "argv": list(argv),
            "timeout_sec": self._timeout_sec if timeout_sec is None else timeout_sec,
            "execution_id": execution_id,
            "workspace_relative_dir": workspace_relative_dir,
            "source_run_epoch": config.identity.epoch,
            "trust": {
                "execution_id": execution_id,
                "workspace_relative_dir": workspace_relative_dir,
                "registerable": None,
                "outputs": [],
            },
        }
        input_hash = "sha256:" + sha256(canonical_json(submission).encode()).hexdigest()
        # The Run snapshot owns the full Skill definition. Keep its immutable identity here.
        submission["skill"] = skill.model_dump(
            mode="json", include={"skill_id", "artifact_id", "version", "checksum"},
        )
        audit = (
            config.deferred_audit_snapshot(call_id)
            if config.deferred_audit_snapshot is not None
            else None
        )
        if audit is not None:
            submission["audit"] = audit
        claim_started = monotonic()
        operation = await claim_local_skill_operation(
            get_session_factory(),
            config.identity,
            actor_user_id=config.actor_user_id,
            source_tool_call_id=call_id,
            input_hash=input_hash,
            submission_json=submission,
            lease_sec=config.lease_sec,
        )
        if operation.execution_owner is None or operation.execution_epoch is None:
            raise RuntimeError("claimed local skill operation missing ownership")
        owner = LocalSkillOwner(
            operation.tenant_id,
            operation.id,
            operation.execution_owner,
            operation.execution_epoch,
            config.identity.run_id,
        )
        ready = asyncio.Event()
        egress_release: Callable[[], None] | None = None

        async def release() -> None:
            try:
                if lease is not None:
                    await self._release_execution_workspace(lease)
            finally:
                if egress_release is not None:
                    egress_release()

        execution_recorded = False

        def record_execution(result: SkillExecutionResult | None = None) -> None:
            nonlocal execution_recorded
            if execution_recorded:
                return
            execution_recorded = True
            recorded = result or SkillExecutionResult(
                status=SkillExecutionStatus.CANCELLED,
                duration_ms=max(0, int((monotonic() - started_at) * 1000)),
            )
            self._record_execution(skill, recorded)

        async def complete(
            entry: LocalSkillEntry,
            result: SkillExecutionResult | None,
            error: BaseException | None,
        ) -> LocalSkillCompletion:
            return await self._complete_long_skill(
                result,
                error,
                owner=entry.owner,
                skill=skill,
                call_id=call_id,
                tool_name=tool_name,
                workspace_dir=workspace_dir,
                execution_id=execution_id,
                record_execution=record_execution,
            )

        entry = LocalSkillEntry(
            owner=owner,
            call_id=call_id,
            tool_name=tool_name,
            task=task,
            cancel_event=cancel_event,
            ready=ready,
            lease_sec=config.lease_sec,
            complete=complete,
            release=release,
            claim_started=claim_started,
            execution_id=execution_id,
            record_execution=record_execution,
        )
        if self._egress is not None:
            egress_release = self._egress.begin_hold()
        config.suspension.stage(
            owner=owner, call_id=call_id, ready=ready, abort=entry.mark_cancel
        )
        try:
            config.supervisor.register(entry)
        except BaseException:
            config.suspension.unstage(call_id)
            if egress_release is not None:
                egress_release()
                egress_release = None
            raise
        if config.mark_deferred_handed_off is not None:
            config.mark_deferred_handed_off(call_id)
        return True

    async def _complete_long_skill(
        self,
        result: SkillExecutionResult | None,
        error: BaseException | None,
        *,
        owner: LocalSkillOwner,
        skill: ResolvedSkill,
        call_id: str,
        tool_name: str,
        workspace_dir: Path | None,
        execution_id: str,
        record_execution: Callable[[SkillExecutionResult | None], None] | None = None,
    ) -> LocalSkillCompletion:
        managed_dir = f"outputs/{execution_id}"
        record = record_execution or (lambda value: self._record_execution(skill, value))  # type: ignore[arg-type]
        if error is not None:
            trust: dict[str, JsonValue] = {
                "execution_id": execution_id,
                "workspace_relative_dir": managed_dir,
                "registerable": False,
                "reason": "NOT_SUCCEEDED",
                "outputs": [],
            }
            if isinstance(error, asyncio.CancelledError):
                record(None)
                return LocalSkillCompletion(
                    interrupted_result(call_id, tool_name), None, None, trust, "CANCELLED"
                )
            return await self._complete_long_error(
                error, call_id=call_id, tool_name=tool_name,
                workspace_dir=workspace_dir, execution_id=execution_id, trust=trust,
            )
        if result is None:
            raise RuntimeError("local skill execution produced neither result nor error")
        record(result)
        pre_trust = _local_skill_trust(
            result,
            (),
            execution_id=execution_id,
            workspace=result.workspace_dir or workspace_dir,
            managed_dir=managed_dir,
        )
        await persist_local_skill_trust(get_session_factory(), owner, pre_trust)
        outputs = await self._register_outputs(
            result, workspace_dir=workspace_dir, execution_id=execution_id,
            guard=lambda session: lock_local_output(session, owner, call_id),
        )
        registered_ids: list[uuid.UUID] = []
        for entry in outputs:
            raw_id = entry.get("artifact_id")
            if raw_id:
                try:
                    registered_ids.append(uuid.UUID(str(raw_id)))
                except ValueError:
                    pass
        tool_result = _skill_tool_result(result, outputs, call_id=call_id)
        trust = _local_skill_trust(
            result, outputs, execution_id=execution_id,
            workspace=result.workspace_dir or workspace_dir, managed_dir=managed_dir,
        )
        return await self._finalize_local_completion(
            tool_result, status="OK", call_id=call_id, tool_name=tool_name,
            trust=trust, exit_reason=_skill_exit_reason(result),
            artifact_ids=tuple(registered_ids),
        )

    async def _complete_long_error(
        self,
        error: BaseException,
        *,
        call_id: str,
        tool_name: str,
        workspace_dir: Path | None,
        execution_id: str,
        trust: dict[str, JsonValue],
    ) -> LocalSkillCompletion:
        if isinstance(error, ToolError):
            outcome, content = error.outcome(), error.content()
        else:
            code = str(getattr(error, "code", "COMMON_INTERNAL_ERROR") or "COMMON_INTERNAL_ERROR")
            retryable = getattr(error, "retryable", None)
            retryable = retryable if isinstance(retryable, bool) else None
            known = getattr(error, "outcome_known", True) is True
            sent = getattr(error, "sent", False) is True
            outcome = tool_exception_outcome(
                code=code, message=str(error), retryable=retryable,
                sent=sent, outcome_known=known,
            )
            content = ToolError(
                code, str(error), retryable=retryable, sent=sent, outcome_known=known
            ).content()
        tool_result = ToolResult(content=content, outcome=outcome, call_id=call_id)
        return await self._finalize_local_completion(
            tool_result, status="ERROR", call_id=call_id, tool_name=tool_name,
            trust=trust, exit_reason="FAILED",
        )

    async def _finalize_local_completion(
        self,
        tool_result: ToolResult,
        *,
        status: str,
        call_id: str,
        tool_name: str,
        trust: dict[str, JsonValue],
        exit_reason: str,
        artifact_ids: tuple[uuid.UUID, ...] = (),
    ) -> LocalSkillCompletion:
        config = self._local_wait
        assert config is not None
        content = tool_result.content
        nul_count = content.count("\x00")
        if nul_count:
            content = visible_nul(content)
            tool_result = replace(tool_result, content=content)
            record_counter(
                NUL_REPLACEMENTS_TOTAL, nul_count, {"layer": "tool"}
            )
            logger.warning(
                "tool_result_nul_sanitized",
                extra={
                    "run_id": str(config.identity.run_id),
                    "tool_name": tool_name,
                    "nul_count": nul_count,
                },
            )
        call = ToolCall(call_id=call_id, name=tool_name, arguments={})
        budget = config.result_budget
        preview = None
        if content:
            preview = preview_head_tail(
                content,
                head_bytes=budget.preview_head_bytes,
                tail_bytes=budget.preview_tail_bytes,
            )
        completed = replace(
            completed_from_result(call, tool_result, status),
            handler_entered=True,
            nul_count=nul_count,
        )
        return LocalSkillCompletion(
            completed_event(completed), preview, None, trust, exit_reason, artifact_ids,
        )

    async def _execute_result_contract(
        self, request: SkillExecutionRequest, skill: ResolvedSkill,
    ) -> SkillExecutionResult:
        contract = frozen_skill_result_contract(skill.frontmatter, checksum=skill.checksum)
        if contract is None:
            return await self._executor.execute(request)
        async with AsyncExitStack() as stack:
            target = None
            if contract.profile is SkillResultProfile.SKILL_REVIEW:
                loader = self._draft_tools.review_archive if self._draft_tools is not None else None
                target = await stack.enter_async_context(
                    review_target(request.argv, loader, settings=process_settings())
                )
            return await self._executor.execute(
                replace(request, result_contract=contract, review_target=target)
            )

    async def _execution_egress(
        self, skill: ResolvedSkill, operation_key: str, timeout_sec: float,
    ) -> tuple[InvocationEgressBroker | None, SkillPlatformContext | None]:
        context, host = self._platform_context, self._egress
        if context is not None:
            context = replace(context, platform_keys=skill_platform_keys(skill.frontmatter))
        if host is None:
            return self._trace_broker(timeout_sec), context
        invocation = await host.host_invocation(operation_key=operation_key, skill_key=skill.key)
        broker = host.broker(
            invocation, deadline_seconds=timeout_sec, load_platform_base_urls=self._load_platform_base_urls,
            capture_window_denials=True,
        )
        if context is not None:
            context = replace(
                context,
                transport_factory=lambda verify: host.transport(
                    invocation,
                    verify=verify,
                    on_limit=broker.note_limit,
                ),
            )
        return broker, context

    async def _acquire_execution_workspace(self, execution_id: str) -> WorkspaceLease | None:
        if self._workspace_store is None or self._workspace_context is None:
            return None
        context = self._workspace_context
        try:
            return await self._workspace_store.acquire(
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                agent_id=context.agent_id,
                execution_id=execution_id,
                run_id=context.run_id,
                lease_sec=max(60.0, self._timeout_sec + 30.0),
                quota_exempt=context.quota_exempt,
            )
        except WorkspaceQuotaExceeded as exc:
            raise SkillToolError(
                ErrorCode.WORKSPACE_QUOTA_EXCEEDED.value,
                _quota_text(
                    "workspace.quota_exceeded",
                    exc.reason,
                    *_quota_values(
                        exc.reason,
                        size_bytes=exc.size_bytes,
                        file_count=exc.file_count,
                        user_size_bytes=exc.user_size_bytes,
                        user_file_count=exc.user_file_count,
                        limits=exc.limits,
                    ),
                    context.locale,
                ),
            ) from exc
        except WorkspaceDeleting as exc:
            raise SkillToolError(ErrorCode.WORKSPACE_DELETING.value, str(exc)) from exc
        except WorkspaceUnavailable as exc:
            raise SkillToolError(ErrorCode.WORKSPACE_UNAVAILABLE.value, str(exc)) from exc

    async def _release_execution_workspace(self, lease: WorkspaceLease) -> None:
        assert self._workspace_store is not None
        try:
            await self._workspace_store.finish(lease)
        except Exception as exc:  # noqa: BLE001 - 释放失败不得覆盖执行结果
            logger.warning(
                "skill_workspace_release_failed execution_id=%s error=%s",
                lease.execution_id,
                type(exc).__name__,
            )

    def _record_execution(self, skill: ResolvedSkill, result: SkillExecutionResult) -> None:
        labels = {"source": str(skill.source)}
        record_outcome(SKILL_EXECUTION_METRIC, result.status.value, labels)
        record_latency(SKILL_EXECUTION_DURATION_SECONDS, result.duration_ms / 1000.0, labels)
        if result.output_notice in {
            "SKILL_OUTPUT_PATH_INVALID",
            "SANDBOX_OUTPUT_LIMIT",
            "SKILL_STDOUT_LIMIT",
        }:
            metric = (
                SKILL_OUTPUT_PATH_INVALID_METRIC
                if result.output_notice == "SKILL_OUTPUT_PATH_INVALID"
                else SANDBOX_OUTPUT_LIMIT_METRIC
            )
            record_outcome(metric, result.output_notice, labels)
        if result.status is SkillExecutionStatus.TIMED_OUT:
            record_outcome(SANDBOX_TIMEOUT_METRIC, result.status.value, labels)
        # 执行日志只带关联字段与封闭状态；trace/request/tenant/user/agent/run 由 logging-kit
        # context 提供，stdout/stderr 正文与平台凭据不得进入日志（design §3.5 可观测性）。
        logger.info(
            "skill_execution",
            extra={
                "skill_key": skill.key,
                "skill_artifact_id": str(skill.artifact_id),
                "source": str(skill.source),
                "status": result.status.value,
                "duration_ms": result.duration_ms,
                "execution_id": self._execution_id,
            },
        )

    async def _register_outputs(
        self,
        result: SkillExecutionResult,
        *,
        workspace_dir: Path | None = None,
        execution_id: str | None = None,
        guard: RegistrationGuard | None = None,
    ) -> list[dict[str, Any]]:
        assessment = assess_skill_outputs(result)
        registrar = self._output_registrar
        workspace = result.workspace_dir or workspace_dir
        managed_dir = ""
        if workspace_dir is not None and execution_id:
            managed_dir = f"outputs/{execution_id}"
        mark = getattr(type(registrar), "mark_skill_execution", None)
        if callable(mark) and managed_dir:
            mark(
                registrar,
                managed_dir,
                registerable=assessment.registerable,
                reason=result.output_notice or assessment.reason,
            )
        entries: list[dict[str, Any]] = []
        for output in result.outputs:
            entry: dict[str, Any] = {
                "relative_path": output.relative_path,
                "size": output.size,
                "checksum": output.checksum,
                "artifact_id": None,
            }
            workspace_relative = _workspace_relative_output_path(
                workspace, output, managed_dir=managed_dir
            )
            if not assessment.registerable:
                reason = result.output_notice or assessment.reason
                entry["error"] = reason
                self._record_rejected_path(
                    result, output, reason, workspace_relative=workspace_relative
                )
                logger.warning(
                    "skill_output_registration_rejected path=%s reason=%s notice=%s",
                    output.relative_path,
                    assessment.reason,
                    result.output_notice,
                )
            elif registrar is None:
                entry["error"] = "OUTPUT_REGISTRATION_UNAVAILABLE"
                self._record_rejected_path(
                    result,
                    output,
                    "OUTPUT_REGISTRATION_UNAVAILABLE",
                    workspace_relative=workspace_relative,
                )
                logger.warning(
                    "skill_output_registration_unavailable path=%s",
                    output.relative_path,
                )
            else:
                allow = getattr(type(registrar), "allow_output", None)
                if callable(allow) and workspace_relative:
                    allow(registrar, workspace_relative, output.checksum)
                try:
                    register_skill = getattr(
                        type(registrar), "register_skill_output", None
                    )
                    if callable(register_skill) and workspace_relative:
                        entry["artifact_id"] = await register_skill(
                            registrar,
                            output,
                            workspace_relative_path=workspace_relative,
                            guard=guard,
                        )
                    elif guard is not None:
                        raise LocalSkillFenceRejected("missing guarded output path")
                    else:
                        entry["artifact_id"] = await registrar.register(output)
                    entry["version"] = 1
                except LocalSkillFenceRejected:
                    raise
                except Exception as exc:  # noqa: BLE001 - 登记失败必须可见，不能吞掉
                    error = str(getattr(exc, "code", type(exc).__name__))
                    entry["error"] = error
                    self._record_rejected_path(
                        result, output, error, workspace_relative=workspace_relative
                    )
                    logger.warning(
                        "skill_output_registration_failed path=%s error=%s",
                        output.relative_path,
                        error,
                    )
            entries.append(entry)
        return entries

    def _record_rejected_path(
        self,
        result: SkillExecutionResult,
        output: OutputFile,
        reason: str,
        *,
        workspace_relative: str = "",
    ) -> None:
        record = getattr(type(self._output_registrar), "record_rejected", None)
        if not callable(record):
            return
        record(self._output_registrar, output.relative_path, reason)
        workspace = result.workspace_dir
        if not workspace_relative and workspace is not None:
            try:
                workspace_relative = output.path.relative_to(workspace).as_posix()
            except ValueError:
                workspace_relative = ""
        if workspace_relative and workspace_relative != output.relative_path:
            record(self._output_registrar, workspace_relative, reason)


def _workspace_relative_output_path(
    workspace: Path | None,
    output: OutputFile,
    *,
    managed_dir: str = "",
) -> str:
    if workspace is not None:
        try:
            return (
                output.path.resolve()
                .relative_to(workspace.resolve())
                .as_posix()
            )
        except (OSError, ValueError):
            pass
    if output.relative_path.startswith("outputs/"):
        return output.relative_path
    if managed_dir:
        return f"{managed_dir}/{output.relative_path}"
    return output.relative_path


def _draft_shell_request(
    arguments: Mapping[str, Any], context: DraftShellContext, call_id: str, timeout_limit: float
) -> DraftShellRequest:
    cwd = arguments.get("cwd", ".")
    reset_data = arguments.get("reset_data", False)
    if not isinstance(cwd, str) or not isinstance(reset_data, bool):
        raise SkillToolError(
            ErrorCode.COMMON_VALIDATION_ERROR.value,
            "cwd must be a string and reset_data must be a boolean",
        )
    return DraftShellRequest(
        tenant_id=context.tenant_id,
        owner_user_id=context.owner_user_id,
        agent_id=context.agent_id,
        draft_id=_require_string(arguments, "draft_id"),
        command=_require_string(arguments, "command"),
        cwd=cwd,
        reset_data=reset_data,
        timeout_sec=_optional_timeout(arguments, limit=timeout_limit),
        execution_id=_workspace_execution_id(context.run_id, call_id),
        run_id=context.run_id,
    )


def _input_schema(properties: Mapping[str, Any], required: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(required),
        "additionalProperties": False,
    }


def _require_string(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SkillToolError(
            ErrorCode.COMMON_VALIDATION_ERROR.value,
            f"{key} must be a non-empty string",
        )
    return value.strip()


def _require_argv(arguments: Mapping[str, Any]) -> tuple[str, ...]:
    try:
        return validate_skill_argv(arguments.get("argv", ()))
    except ValueError as exc:
        raise SkillToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, str(exc)) from exc


def _require_input(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    value = arguments.get("input")
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise SkillToolError(
            ErrorCode.COMMON_VALIDATION_ERROR.value,
            "input must be a JSON object",
        )
    return value


def _optional_timeout(arguments: Mapping[str, Any], *, limit: float) -> float:
    value = arguments.get("timeout_sec")
    if value is None:
        return max(limit, 0.001)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError("timeout_sec must be a positive number")
    return min(float(value), max(limit, 0.001))


def _workspace_execution_id(run_id: str, call_id: str) -> str:
    """Stable safe directory from the FULL Run/call identity, never a budget key."""
    identity = json.dumps([str(run_id), str(call_id)], ensure_ascii=True, separators=(",", ":"))
    return "skill-" + uuid.uuid5(uuid.NAMESPACE_URL, identity).hex


def _matches(skill: PromptSkill, terms: Sequence[str]) -> bool:
    """空白切词后**每个词都要命中**（`key`/`name`/`description`/`platform_label`，大小写不敏感）。

    取 AND 不取 OR：中文没有词边界，多词查询本就少见，而 OR 会让「策略 检查」匹配一大片无关
    技能、把结果上限吃满。子串匹配是不引入分词器的唯一可靠做法。
    """
    haystack = " ".join(
        part for part in (skill.key, skill.name, skill.description, skill.platform_label or "") if part
    ).casefold()
    return all(term in haystack for term in terms)


def _resolve_resource(root: Path, relative: str) -> Path:
    if Path(relative).is_absolute():
        raise SkillToolError(
            ErrorCode.COMMON_VALIDATION_ERROR.value,
            "resource path must be relative",
        )
    resolved_root = root.resolve()
    target = (resolved_root / relative).resolve()
    if target == resolved_root or resolved_root not in target.parents:
        raise SkillToolError(
            ErrorCode.COMMON_VALIDATION_ERROR.value,
            "resource path escapes the skill package",
        )
    if not target.is_file():
        raise SkillToolError(SKILL_RESOURCE_NOT_FOUND, f"resource not found: {relative}")
    return target


def _guard_invocation(
    skill: ResolvedSkill,
    *,
    input_data: Mapping[str, Any],
    argv: Sequence[str],
) -> None:
    """Validate the default-entrypoint contract before starting a skill process."""
    try:
        guard_skill_invocation(
            skill.frontmatter if isinstance(skill.frontmatter, Mapping) else {},
            input_data=input_data,
            argv=argv,
        )
    except SkillContractError as exc:
        raise SkillToolError(
            "SKILL_INVOCATION_INVALID",
            exc.message,
            dict(exc.detail),
            diagnostic=exc.diagnostic,
            retryable=exc.retryable,
        ) from exc


def _manifest_payload(package: SkillPackage, metadata: Mapping[str, object]) -> dict[str, Any]:
    manifest = package.manifest
    payload: dict[str, Any] = {
        "name": manifest.name,
        "description": manifest.description,
        "execution": manifest.execution.value,
        "platform_label": manifest.platform_label,
    }
    try:
        entrypoint = frozen_script(package.root, metadata) or select_entry_script(package.root)
    except SkillExecutionError:
        entrypoint = None
    if entrypoint is not None:
        payload["entrypoint"] = entrypoint.relative_to(package.root.resolve()).as_posix()
    if manifest.invocation_contract is not None:
        payload["invocation_contract"] = manifest.invocation_contract.model_dump(
            mode="json", by_alias=True
        )
    return payload


def _skill_exit_reason(result: SkillExecutionResult) -> str:
    if result.status is SkillExecutionStatus.TIMED_OUT:
        return "TIMED_OUT"
    if result.status is SkillExecutionStatus.CANCELLED:
        return "CANCELLED"
    if result.status is SkillExecutionStatus.FAILED:
        return "FAILED"
    return "COMPLETED"


def _local_skill_trust(
    result: SkillExecutionResult,
    outputs: Sequence[Mapping[str, Any]],
    *,
    execution_id: str,
    workspace: Path | None,
    managed_dir: str,
) -> dict[str, JsonValue]:
    assessment = assess_skill_outputs(result)
    by_path = {str(entry.get("relative_path") or ""): entry for entry in outputs}
    items: list[JsonValue] = []
    for output in result.outputs:
        entry = by_path.get(output.relative_path, {})
        items.append(
            {
                "relative_path": output.relative_path,
                "workspace_relative_path": _workspace_relative_output_path(
                    workspace, output, managed_dir=managed_dir
                ),
                "size": output.size,
                "checksum": output.checksum,
                "artifact_id": (
                    str(entry["artifact_id"]) if entry.get("artifact_id") else None
                ),
                "error": str(entry["error"]) if entry.get("error") else None,
            }
        )
    return {
        "execution_id": execution_id,
        "workspace_relative_dir": managed_dir,
        "registerable": assessment.registerable,
        "reason": str(result.output_notice or assessment.reason),
        "outputs": items,
    }


def _registration_records(
    outputs: Sequence[Mapping[str, Any]],
) -> tuple[OutputRegistrationRecord, ...]:
    return tuple(
        OutputRegistrationRecord(
            relative_path=str(entry.get("relative_path") or ""),
            checksum=str(entry.get("checksum") or ""),
            artifact_id=(
                str(entry["artifact_id"]) if entry.get("artifact_id") else None
            ),
            version=str(entry["version"]) if entry.get("version") is not None else None,
            error_code=(
                str(entry["error"]) if entry.get("error") is not None else None
            ),
        )
        for entry in outputs
    )


def _outcome_with_output_report(
    outcome: ExecutionOutcome,
    report: OutputRegistrationReport,
) -> ExecutionOutcome:
    return apply_output_report(outcome, report)


def _skill_tool_result(
    result: SkillExecutionResult,
    outputs: Sequence[Mapping[str, Any]],
    *,
    call_id: str = "",
) -> ToolResult:
    if result.platform_window_limited:
        return _window_limited_result(result, outputs)
    outcome = skill_result_outcome(
        status=str(result.status),
        stdout=result.stdout,
        stderr=result.stderr,
        result=result.result,
        exit_code=result.exit_code,
        output_truncated=result.output_truncated,
        execution_status=result.execution_status,
        business_conclusion=result.business_conclusion,
        result_error_code=result.result_error_code,
        execution_started=result.execution_started,
        output_notice=result.output_notice,
        profile_failure_cause=(
            result.profile_failure_cause.value
            if result.profile_failure_cause is not None
            else None
        ),
    )
    report = output_registration_report(
        result, _registration_records(outputs), tool_call_id=call_id
    )
    outcome = _outcome_with_output_report(outcome, report)
    return ToolResult(
        content=_execution_payload(result, outputs, outcome, report=report),
        outcome=outcome,
    )


def _window_limited_result(
    result: SkillExecutionResult, outputs: Sequence[Mapping[str, Any]],
) -> ToolResult:
    artifacts = tuple(
        ArtifactRef(
            artifact_id=str(entry["artifact_id"]),
            media_type=mimetypes.guess_type(str(entry["relative_path"]))[0] or "application/octet-stream",
            filename=PurePosixPath(str(entry["relative_path"])).name,
            checksum=str(entry["checksum"]),
            size=int(entry["size"]),
            role=ArtifactRole.ATTACHMENT,
        )
        for entry in outputs if entry.get("artifact_id")
    )
    return ToolResult(
        content=json.dumps({
            "status": BusinessStatus.RATE_LIMITED,
            "error_code": "LOCAL_RATE_LIMITED",
            "output_artifact_ids": [artifact.artifact_id for artifact in artifacts],
        }),
        outcome=ExecutionOutcome(
            business_status=BusinessStatus.RATE_LIMITED,
            failure_layer=FailureLayer.CONTENT,
            error_code="LOCAL_RATE_LIMITED",
            exit_code=result.exit_code,
        ),
        artifacts=artifacts,
    )


def _execution_payload(
    result: SkillExecutionResult,
    outputs: Sequence[Mapping[str, Any]] = (),
    outcome: ExecutionOutcome | None = None,
    *,
    report: OutputRegistrationReport | None = None,
) -> str:
    if report is None:
        report = output_registration_report(result, _registration_records(outputs))
    payload: dict[str, Any] = {
        "status": result.status.value,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "result": result.result,
        "duration_ms": result.duration_ms,
        "exit_code": result.exit_code,
        "outputs": [dict(entry) for entry in outputs if entry.get("artifact_id")],
        "output_notice": result.output_notice,
        "output_truncated": result.output_truncated,
        "required_count": report.required_count,
        "all_required_registered": report.all_required_registered,
        "registration_failures": [dict(item) for item in report.failures],
        "artifact_refs": [item.as_payload() for item in report.artifact_refs],
    }
    if result.profile_failure_cause is not None:
        payload["profile_failure_cause"] = result.profile_failure_cause.value
    if outcome is not None and outcome.evidence.diagnostic:
        payload["diagnostic"] = dict(outcome.evidence.diagnostic)
    if outcome is not None and outcome.error_code:
        # 失败分类回给模型：只有 stderr 自然语言时，模型容易把同一调用原样重发。
        payload["error"] = {
            "code": outcome.error_code,
            "message": outcome.error_message,
            "retryable": outcome.retryable,
        }
    if result.execution_status is not None:
        payload["execution_status"] = result.execution_status.value
    if result.business_conclusion is not None:
        payload["business_status"] = result.business_conclusion.value
    primary_code = outcome.error_code if outcome is not None else result.result_error_code
    if primary_code is not None:
        payload["error_code"] = primary_code
    if result.platform_sessions:
        payload["platform_sessions"] = result.platform_sessions
    return json.dumps(payload, ensure_ascii=False)


def _quota_values(
    reason: str,
    *,
    size_bytes: int,
    file_count: int,
    user_size_bytes: int,
    user_file_count: int,
    limits: Any,
) -> tuple[int, int | str]:
    if reason == "workspace_size":
        return size_bytes, limits.workspace_bytes if limits is not None else "?"
    if reason == "workspace_files":
        return file_count, limits.file_limit if limits is not None else "?"
    if reason == "user_size":
        return user_size_bytes, limits.user_bytes if limits is not None else "?"
    return user_file_count, limits.file_limit if limits is not None else "?"


def _quota_text(
    key: str,
    reason: str,
    used: int,
    limit: int | str,
    locale: str,
) -> str:
    return agent_message(
        key,
        locale,
        reason=agent_message(f"workspace.quota_reason.{reason}", locale),
        used=used,
        limit=limit,
        command=agent_message("workspace.quota_cleanup_command", locale),
    )


def _workspace_quota_error(exc: WorkspaceQuotaExceeded, locale: str) -> ToolError:
    used, limit = _quota_values(
        exc.reason,
        size_bytes=exc.size_bytes,
        file_count=exc.file_count,
        user_size_bytes=exc.user_size_bytes,
        user_file_count=exc.user_file_count,
        limits=exc.limits,
    )
    detail = {
        "reason": agent_message(f"workspace.quota_reason.{exc.reason}", locale),
        "used": str(used),
        "limit": str(limit),
    }
    return ToolError(
        exc.code,
        _quota_text("workspace.quota_exceeded", exc.reason, used, limit, locale),
        detail=detail,
        diagnostic={"detail": detail},
    )


def _failed_platform_keys(report: Mapping[str, object] | None) -> tuple[str, ...]:
    """Point the model at the platform(s) that actually failed, not the first key."""
    if not isinstance(report, Mapping):
        return ()
    platforms = report.get("platforms")
    if not isinstance(platforms, list):
        return ()
    keys: list[str] = []
    for item in platforms:
        if not isinstance(item, Mapping) or item.get("available") is not False:
            continue
        key = item.get("key")
        if isinstance(key, str) and key:
            keys.append(key)
    return tuple(dict.fromkeys(keys))


def skill_platform_keys(frontmatter: Mapping[str, Any]) -> tuple[str, ...]:
    value = frontmatter.get("platforms", [])
    if not isinstance(value, list) or any(not isinstance(k, str) or not k for k in value):
        raise SkillToolError("SKILL_PLATFORMS_INVALID", "Skill platforms must be a list of platform keys")
    return tuple(dict.fromkeys(value))
