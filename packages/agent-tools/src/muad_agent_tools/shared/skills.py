"""Skill catalogue and resource contracts, with host-specific model input ordering."""

from collections.abc import Mapping

from muad_agent_core.tools import ToolCapability, ToolConcurrency, ToolDefinition, ToolEffect, ToolHandler

LOAD_SKILL_TOOL = "load_skill"
READ_SKILL_RESOURCE_TOOL = "read_skill_resource"
SEARCH_SKILLS_TOOL = "search_skills"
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
# 工具描述写清何时用；省略 query 列出全部（2026-11-21：空 query 曾把 Run 首轮判死）。
SEARCH_SKILLS_DESCRIPTION = (
    "Search the available skills by keyword (matches key, name and description); "
    "omit query to list the catalog (bounded). The system prompt lists only the leading part "
    "of the catalog; use this to find any skill that is not listed there. Returns catalog "
    "entries, so a match can be passed straight to load_skill or execute target=skill."
)


def _catalog_resource_key(arguments: Mapping[str, object]) -> str:
    return "skills:catalog"


def skill_resource_key(arguments: Mapping[str, object]) -> str | None:
    key = arguments.get("skill_key")
    return f"skill:{key}" if isinstance(key, str) and key else None


def _schema(properties: dict[str, object], required: list[str], worker: bool) -> dict[str, object]:
    # 模型输入保留各自的字段顺序。Worker 的可选查询没有 required 字段。
    if worker:
        schema: dict[str, object] = {"type": "object"}
        if required:
            schema["required"] = required
        return {**schema, "additionalProperties": False, "properties": properties}
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def skill_read_definitions(
    *, load: ToolHandler, search: ToolHandler, read: ToolHandler, max_page_lines: int, worker: bool,
) -> tuple[ToolDefinition, ...]:
    concurrency = ToolConcurrency.SERIAL if worker else ToolConcurrency.PARALLEL_READ
    catalog = ToolDefinition(
        name=SEARCH_SKILLS_TOOL,
        description=(
            "Search the frozen skill catalog by key or name." if worker else SEARCH_SKILLS_DESCRIPTION
        ),
        input_schema=_schema({"query": {"type": "string"}}, [], worker),
        effect=ToolEffect.READ,
        handler=search,
        capabilities=frozenset({ToolCapability.SKILL_CATALOG}),
        externalizable_result=worker,
        concurrency=concurrency,
        resource_key=None if worker else _catalog_resource_key,
    )
    instructions = ToolDefinition(
        name=LOAD_SKILL_TOOL,
        description="Load a frozen skill's instructions." if worker else LOAD_SKILL_DESCRIPTION,
        input_schema=_schema({"skill_key": {"type": "string"}}, ["skill_key"], worker),
        effect=ToolEffect.READ,
        handler=load,
        capabilities=frozenset({ToolCapability.SKILL_INSTRUCTIONS}),
        externalizable_result=False,
    )
    resource = ToolDefinition(
        name=READ_SKILL_RESOURCE_TOOL,
        description=(
            "Read one text resource from a frozen skill." if worker else READ_SKILL_RESOURCE_TOOL_DESCRIPTION
        ),
        input_schema=_schema(
            {
                "skill_key": {"type": "string"}, "path": {"type": "string"},
                "offset_line": {"type": "integer", "minimum": 0},
                "limit_lines": {"type": "integer", "minimum": 1, "maximum": max_page_lines},
            },
            ["skill_key", "path"], worker,
        ),
        effect=ToolEffect.READ,
        handler=read,
        capabilities=frozenset({ToolCapability.SKILL_RESOURCE}),
        externalizable_result=False,
        concurrency=concurrency,
        resource_key=None if worker else skill_resource_key,
    )
    if worker:
        return instructions, resource, catalog
    return catalog, instructions, resource
