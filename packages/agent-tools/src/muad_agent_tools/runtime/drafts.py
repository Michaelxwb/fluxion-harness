from collections.abc import Mapping
from typing import Any

from muad_agent_core.skill.draft_shell import DraftShellError
from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolHandler

DRAFT_TOOL_NAME = "skill_draft"
DRAFT_ACTIONS = frozenset(
    {"create", "get", "read", "write", "delete", "review", "status", "submit", "import"}
)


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
    'argv=["--target", "skill-drafts/<key>", "--format", "json"]): '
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


def require_string(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"{key} must be a non-empty string")
    return value.strip()


def optional_string(arguments: Mapping[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"{key} must be a string")
    return value


def import_source(arguments: Mapping[str, object]) -> tuple[str, str]:
    artifact_id = (optional_string(arguments, "artifact_id") or "").strip()
    skill_key = (optional_string(arguments, "skill_key") or "").strip()
    if not artifact_id and not skill_key:
        raise DraftShellError("COMMON_VALIDATION_ERROR", "one of artifact_id or skill_key is required")
    if artifact_id and skill_key:
        raise DraftShellError("COMMON_VALIDATION_ERROR", "artifact_id and skill_key are mutually exclusive")
    return artifact_id, skill_key


def optional_int(arguments: Mapping[str, Any], key: str) -> int | None:
    value: object = arguments.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"{key} must be a positive integer")
    return int(value)


def resolve_expected_revision(arguments: Mapping[str, Any], resolved: int | None, *, action: str) -> int:
    """区分缺失与非法，保留 CAS：key 可解析当前 revision，draft_id 必须显式携带。"""
    if arguments.get("expected_revision") is None:
        if resolved is not None:
            return resolved
        raise DraftShellError(
            "COMMON_VALIDATION_ERROR",
            f"{action}: missing expected_revision; read the draft for its current revision "
            "and pass expected_revision, or address the draft by key",
        )
    revision = optional_int(arguments, "expected_revision")
    if revision is None:
        raise DraftShellError(
            "COMMON_VALIDATION_ERROR", f"{action}: expected_revision must be a positive integer"
        )
    return revision


def draft_definition(handler: ToolHandler, *, max_page_lines: int) -> ToolDefinition:
    return ToolDefinition(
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
                    "maximum": max_page_lines,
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
        handler=handler,
    )
