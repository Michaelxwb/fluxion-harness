"""Skill 草稿 Runtime 工具（API-03 / API-04 / API-12）。

身份（tenant / owner / agent）只从受信 ``DraftShellContext`` 取，模型只能提供
draft_id、路径、内容、版本等业务参数；不得覆盖 tenant/owner。

工具与内部端点一一对应：

- ``skill_draft_create``  → POST   /internal/skills/drafts
- ``skill_draft_read``    → GET    /internal/skills/drafts/{id}/files
- ``skill_draft_write``   → PUT    /internal/skills/drafts/{id}/files
- ``skill_draft_delete``  → DELETE /internal/skills/drafts/{id}[/files]
- ``skill_draft_review``  → POST   /internal/skills/drafts/{id}/review
- ``skill_draft_status``  → GET    /internal/skills/drafts/{id}/status
- ``skill_draft_submit``  → POST   /internal/skills/drafts/{id}/submit
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NoReturn

from muad_agent_core.skill.draft_shell import DraftShellArchive, DraftShellChange, DraftShellError
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolError, ToolResult
from muad_agent_tools.ports import DraftArchive, PortError, SkillCatalogPort
from muad_skill_sdk.skill_resources import (
    MAX_RESOURCE_PAGE_LINES,
    RESOURCE_PAGE_BYTES,
    line_page_text,
)

from .draft_import import ArtifactPackageReader, PackageImportError, extract_package_members
from .skill_draft_client import ConsoleSkillDraftClient

DRAFT_TOOL_NAME = "skill_draft"
DRAFT_ACTIONS = frozenset(
    {"create", "get", "read", "write", "delete", "review", "status", "submit", "import"}
)
#: `import` 是 Python 关键字，不能直接做方法名；其余动作保持「action 即方法名」。
_ACTION_METHODS = {"import": "import_package"}
DRAFT_TOOL_NAMES = frozenset({DRAFT_TOOL_NAME})


def _draft_write_targets(arguments: Mapping[str, Any]) -> frozenset[str]:
    draft_id = arguments.get("draft_id")
    key = arguments.get("key")
    identity = draft_id if isinstance(draft_id, str) and draft_id else key
    return frozenset({f"draft:{identity}" if isinstance(identity, str) and identity else "draft"})


DRAFT_TOOL_DESCRIPTION = (
    "Manage the current user's skill draft (tenant + user + agent scoped). "
    "Address a draft by draft_id (UUID) or by key (the skill name); create(key) is "
    "idempotent and returns draft_id/revision, and key works on every other action too. "
    "Actions: create(key), get(draft_id|key), read(draft_id|key, path[, offset_line, limit_lines]), "
    "write(draft_id|key, path, content, expected_revision), "
    "delete(draft_id|key, expected_revision[, path]), "
    "review(draft_id|key), status(draft_id|key), "
    "import(draft_id|key, artifact_id|skill_key, expected_revision), "
    "submit(draft_id|key, expected_revision[, version, default_script]). "
    "write/delete/import/submit use revision CAS: expected_revision is required when "
    "addressing a draft by draft_id (get/status/read return the current revision); when "
    "addressing by key it may be omitted and resolves to the current revision. "
    "All paths are relative to the draft root (the directory that holds SKILL.md); "
    'read with path="" (or no path) lists the draft root. UTF-8 text files are returned '
    "in line pages; continue with the returned next_offset_line until truncated=false. "
    "get/status report "
    "has_unsubmitted_changes and the effective artifact id/version. "
    "import copies an uploaded archive (zip) or the current Run's effective Skill package "
    "into the draft, byte for byte: use artifact_id for an uploaded/exported archive, or "
    "skill_key to base a draft on an effective platform Skill (binary files included). "
    "Do not use read_skill_resource to reconstruct a package; it is text-only and misses "
    "binary or non-text members. "
    "Never import a plain upload (image, PDF, data "
    "file) — those are read with read_attachment and do not belong in a draft; non-archive "
    "attachments are rejected. import adds or overwrites the package's files and leaves other "
    "draft files untouched. "
    "expected_revision is required for draft_id addressing and defaults to the resolved "
    "current revision only when the draft is addressed by key. "
    "Self-test the draft only with execute target=draft (`python -m py_compile {entry}`, then "
    "`python {entry}`); never run draft code or write files under skill-drafts/ with "
    "execute target=workspace — that is the live draft, writes bypass revision CAS and junk such as "
    "__pycache__ ends up in the draft. "
    "Before you deliver the draft to the user or submit it, review it with the "
    "self-skill-review skill (execute target=skill with skill_key=self-skill-review, input={}, "
    "argv=[\"--target\", \"skill-drafts/<key>\", \"--format\", \"json\"]): "
    "show the error/warning summary to the user and fix errors "
    "first. If the draft changed since that review (its revision moved), review again "
    "before submitting. The review is advisory and never blocks submit. "
    "submit publishes the draft for approval but does not release or delete it: the draft "
    "and its files remain available for further edits and another submit. Identity comes "
    "from the run; never pass tenant/user/agent."
)

_STRING = {"type": "string"}
_INT = {"type": "integer", "minimum": 1}


def _schema(properties: Mapping[str, Any], required: tuple[str, ...]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(required),
        "additionalProperties": False,
    }


def _require_string(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"{key} must be a non-empty string")
    return value.strip()


def _optional_string(arguments: Mapping[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"{key} must be a string")
    return value


def _optional_int(arguments: Mapping[str, Any], key: str) -> int | None:
    value: object = arguments.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"{key} must be a positive integer")
    return int(value)


def _resolve_expected_revision(
    arguments: Mapping[str, Any], resolved: int | None, *, action: str
) -> int:
    """区分缺失与非法，保留 CAS：key 可解析当前 revision，draft_id 必须显式携带。"""
    if arguments.get("expected_revision") is None:
        if resolved is not None:
            return resolved
        raise DraftShellError(
            "COMMON_VALIDATION_ERROR",
            f"{action}: missing expected_revision; read the draft for its current revision "
            "and pass expected_revision, or address the draft by key",
        )
    revision = _optional_int(arguments, "expected_revision")
    if revision is None:
        raise DraftShellError(
            "COMMON_VALIDATION_ERROR", f"{action}: expected_revision must be a positive integer"
        )
    return revision


def _error_result(
    code: str, message: str, data: Mapping[str, Any] | None = None
) -> NoReturn:
    raise ToolError(code, message, detail=data)


class SkillDraftTools:
    """把 Console 草稿内部 API 包装成受信 Runtime 工具。"""

    def __init__(
        self,
        client: ConsoleSkillDraftClient,
        context: Any,
        *,
        packages: ArtifactPackageReader | None = None,
        catalog: SkillCatalogPort | None = None,
    ) -> None:
        self._client = client
        self._context = context
        #: 导入用：按 Run 上下文读归档附件字节；没有装配时导入动作明确报不可用。
        self._packages = packages
        #: 当前 Run 生效 Skill 的原始包；用于基于已有 Skill 建草稿，不依赖导出授权。
        self._catalog = catalog

    @property
    def _identity(self) -> tuple[str, str]:
        return str(self._context.tenant_id), str(self._context.owner_user_id)

    async def archive(
        self, *, draft_id: str | None = None, key: str | None = None,
        if_none_match: str | None = None,
    ) -> DraftArchive:
        tenant_id, owner_user_id = self._identity
        return await self._client.export_archive(
            draft_id=draft_id,
            key=key,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            agent_id=str(self._context.agent_id),
            if_none_match=if_none_match,
        )

    async def review_archive(self, key: str) -> DraftShellArchive:
        archive = await self.archive(key=key)
        if archive.content is None:
            raise DraftShellError("COMMON_INTERNAL_ERROR", "draft review archive body is missing")
        return DraftShellArchive(
            draft_id=archive.draft_id,
            revision=archive.revision,
            zip_bytes=archive.content,
            agent_id=str(self._context.agent_id),
        )

    def definitions(self) -> tuple[ToolDefinition, ...]:
        """单一入口：模型用 action 选择操作，不再暴露 8 个独立工具。"""
        return (
            ToolDefinition(
                name=DRAFT_TOOL_NAME,
                description=DRAFT_TOOL_DESCRIPTION,
                input_schema=_schema(
                    {
                        "action": {"type": "string", "enum": sorted(DRAFT_ACTIONS)},
                        "key": _STRING,
                        "draft_id": _STRING,
                        "path": _STRING,
                        "offset_line": {"type": "integer", "minimum": 0},
                        "limit_lines": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_RESOURCE_PAGE_LINES,
                        },
                        "content": _STRING,
                        "artifact_id": _STRING,
                        "skill_key": _STRING,
                        "expected_revision": {
                            **_INT,
                            "description": (
                                "Required for write/delete/import/submit with draft_id; "
                                "optional with key (resolved current revision)."
                            ),
                        },
                        "version": _STRING,
                        "default_script": _STRING,
                    },
                    ("action",),
                ),
                effect=ToolEffect.EXTERNAL,
                write_targets=_draft_write_targets,
                handler=self.dispatch,
            ),
        )

    async def dispatch(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        action = arguments.get("action")
        if action not in DRAFT_ACTIONS:
            raise ToolError(
                "COMMON_VALIDATION_ERROR", f"unsupported draft action: {action!r}"
            )
        handler: Callable[..., Awaitable[str]] = getattr(
            self, _ACTION_METHODS.get(str(action), str(action))
        )
        return ToolResult(await handler(arguments, call_id=call.call_id))

    async def _resolve_draft(self, arguments: Mapping[str, Any]) -> tuple[str, int | None]:
        """draft_id 或 key 二选一；key 走幂等 create 解析成 draft_id 与当前 revision。

        模型说“weather-query 草稿”时手里通常只有 key：让它为了拿 UUID 先失败一次再自查，
        等于给流程加一道无意义的路障。同时给出 draft_id 与 key 时必须指向同一份草稿，
        不一致要显式报错，不能静默用其中一个。
        """
        explicit_raw = _optional_string(arguments, "draft_id")
        explicit = explicit_raw.strip() if explicit_raw else ""
        key_raw = _optional_string(arguments, "key")
        key = key_raw.strip() if key_raw else ""
        if not explicit and not key:
            raise DraftShellError(
                "COMMON_VALIDATION_ERROR",
                "pass draft_id (UUID) or key (the skill name); create(key) returns draft_id",
            )
        tenant_id, owner_user_id = self._identity
        agent_id = str(self._context.agent_id)
        if explicit and not key:
            return explicit, None
        if explicit:
            data = await self._client.metadata(
                explicit,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=agent_id,
            )
            actual_key = data.get("key")
            if not isinstance(actual_key, str) or actual_key != key:
                raise DraftShellError(
                    "COMMON_VALIDATION_ERROR",
                    f"draft_id {explicit!r} and key {key!r} identify different drafts; "
                    "pass only one",
                )
            return explicit, self._revision_of(data)
        data = await self._client.create(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            agent_id=agent_id,
            key=key,
        )
        draft_id = str(data.get("draft_id") or data.get("id") or "")
        if not draft_id:
            raise DraftShellError("COMMON_CONFLICT", f"draft {key!r} could not be resolved")
        return draft_id, self._revision_of(data)

    @staticmethod
    def _revision_of(data: Mapping[str, Any]) -> int | None:
        revision = data.get("revision")
        return int(revision) if isinstance(revision, int) and revision > 0 else None

    async def create(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            data = await self._client.create(
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
                key=_require_string(arguments, "key"),
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(_with_draft_id(data), ensure_ascii=False)

    async def get(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            draft_id, _ = await self._resolve_draft(arguments)
            data = await self._client.metadata(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(_with_draft_id(data), ensure_ascii=False)

    async def read(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            offset_line = arguments.get("offset_line", 0)
            limit_lines = arguments.get("limit_lines", MAX_RESOURCE_PAGE_LINES)
            if type(offset_line) is not int or offset_line < 0:
                raise DraftShellError(
                    "COMMON_VALIDATION_ERROR", "offset_line must be a non-negative integer"
                )
            if (
                type(limit_lines) is not int
                or limit_lines < 1
                or limit_lines > MAX_RESOURCE_PAGE_LINES
            ):
                raise DraftShellError(
                    "COMMON_VALIDATION_ERROR",
                    f"limit_lines must be in 1..{MAX_RESOURCE_PAGE_LINES}",
                )
            tenant_id, owner_user_id = self._identity
            draft_id, _ = await self._resolve_draft(arguments)
            data = await self._client.read(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
                path=_optional_string(arguments, "path") or "",
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        if data.get("type") == "file" and data.get("encoding") == "utf-8":
            content = data.get("content")
            if not isinstance(content, str):
                raise ToolError(
                    "COMMON_INTERNAL_ERROR", "draft read returned non-text file content"
                )
            page, next_line, truncated, total_lines = line_page_text(
                content,
                offset_line=offset_line,
                limit_lines=limit_lines,
                byte_limit=RESOURCE_PAGE_BYTES,
            )
            data = {
                **data,
                "content": page,
                "next_offset_line": next_line,
                "truncated": truncated,
                "total_lines": total_lines,
            }
        return json.dumps(data, ensure_ascii=False)

    async def write(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            draft_id, resolved = await self._resolve_draft(arguments)
            revision = _resolve_expected_revision(arguments, resolved, action="write")
            data = await self._client.write(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
                path=_require_string(arguments, "path"),
                content=_optional_string(arguments, "content") or "",
                expected_revision=revision,
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(data, ensure_ascii=False)

    async def delete(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            draft_id, resolved = await self._resolve_draft(arguments)
            path = _optional_string(arguments, "path")
            if path is None:
                data = await self._client.delete(
                    draft_id,
                    tenant_id=tenant_id,
                    owner_user_id=owner_user_id,
                    agent_id=str(self._context.agent_id),
                    expected_revision=_resolve_expected_revision(
                        arguments, resolved, action="delete"
                    ),
                )
            else:
                data = await self._client.delete_file(
                    draft_id,
                    tenant_id=tenant_id,
                    owner_user_id=owner_user_id,
                    agent_id=str(self._context.agent_id),
                    path=path,
                    expected_revision=_resolve_expected_revision(
                        arguments, resolved, action="delete"
                    ),
                )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(data, ensure_ascii=False)

    async def review(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            draft_id, _ = await self._resolve_draft(arguments)
            data = await self._client.review(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(data, ensure_ascii=False)

    async def status(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            draft_id, _ = await self._resolve_draft(arguments)
            data = await self._client.status(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(data, ensure_ascii=False)

    async def submit(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        try:
            tenant_id, owner_user_id = self._identity
            draft_id, resolved = await self._resolve_draft(arguments)
            revision = _resolve_expected_revision(arguments, resolved, action="submit")
            data = await self._client.submit(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
                expected_revision=revision,
                version=_optional_string(arguments, "version"),
                default_script=_optional_string(arguments, "default_script"),
                submitted_agent_id=str(self._context.agent_id),
                submitted_channel=None,
            )
        except DraftShellError as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(data, ensure_ascii=False)

    async def import_package(self, arguments: Mapping[str, Any], *, call_id: str) -> str:
        """把一个上传的包或当前 Run 生效 Skill 的原始包按成员写进草稿。"""
        try:
            tenant_id, owner_user_id = self._identity
            artifact_id = _optional_string(arguments, "artifact_id")
            artifact_id = artifact_id.strip() if artifact_id is not None else None
            skill_key = _optional_string(arguments, "skill_key")
            skill_key = skill_key.strip() if skill_key is not None else None
            if not artifact_id and not skill_key:
                raise DraftShellError(
                    "COMMON_VALIDATION_ERROR", "one of artifact_id or skill_key is required"
                )
            if artifact_id and skill_key:
                raise DraftShellError(
                    "COMMON_VALIDATION_ERROR", "artifact_id and skill_key are mutually exclusive"
                )
            package_version = ""
            if skill_key:
                if self._catalog is None:
                    raise DraftShellError(
                        "COMMON_INTERNAL_ERROR", "skill package import is unavailable"
                    )
                try:
                    package = await self._catalog.raw_package(skill_key)
                except PortError as exc:
                    raise DraftShellError(exc.code, exc.message) from exc
                if package is None:
                    raise DraftShellError(
                        "SKILL_NOT_EFFECTIVE", f"skill is not effective: {skill_key}"
                    )
                raw = package.content
                package_version = package.version
            else:
                if self._packages is None:
                    raise DraftShellError(
                        "COMMON_INTERNAL_ERROR", "package import is unavailable"
                    )
                assert artifact_id is not None
                raw = await self._packages.read(
                    artifact_id, tenant_id=tenant_id, owner_user_id=owner_user_id
                )
            members = extract_package_members(raw)
            draft_id, resolved = await self._resolve_draft(arguments)
            revision = _resolve_expected_revision(arguments, resolved, action="import")
            source = (
                {"skill_key": skill_key, "version": package_version}
                if skill_key
                else {"artifact_id": artifact_id}
            )
            if not members:
                return json.dumps(
                    {
                        "draft_id": draft_id,
                        **source,
                        "revision": revision,
                        "imported_files": [],
                        "message": "压缩包内没有文件，草稿未改动",
                    },
                    ensure_ascii=False,
                )
            changes = tuple(
                DraftShellChange(path=member.path, content=member.data) for member in members
            )
            data = await self._client.apply(
                draft_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                agent_id=str(self._context.agent_id),
                expected_revision=revision,
                changes=changes,
            )
        except (DraftShellError, PackageImportError) as exc:
            return _error_result(exc.code, exc.message, getattr(exc, "data", None))
        return json.dumps(
            {
                **data,
                "draft_id": draft_id,
                **source,
                "imported_files": [member.path for member in members],
            },
            ensure_ascii=False,
        )

def _with_draft_id(data: dict[str, Any]) -> dict[str, Any]:
    """Console 的 draft_view 用 `id`；工具返回同时给 `draft_id`，模型不必猜键名。"""
    if "draft_id" not in data and isinstance(data.get("id"), str):
        return {**data, "draft_id": data["id"]}
    return data


__all__ = ["DRAFT_TOOL_NAMES", "SkillDraftTools"]
