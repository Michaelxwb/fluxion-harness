"""Chat-only literal search over a skill resource."""

from muad_agent_core.tools import ToolCapability, ToolConcurrency, ToolDefinition, ToolEffect, ToolHandler

from ..shared.skills import skill_resource_key

SEARCH_SKILL_RESOURCE_TOOL = "search_skill_resource"
SEARCH_SKILL_RESOURCE_TOOL_DESCRIPTION = (
    "Literal search inside one skill package text resource; returns line hits with optional context."
)


def search_skill_resource_definition(
    handler: ToolHandler, *, max_hits: int, max_context_lines: int,
) -> ToolDefinition:
    return ToolDefinition(
        name=SEARCH_SKILL_RESOURCE_TOOL,
        description=SEARCH_SKILL_RESOURCE_TOOL_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "skill_key": {"type": "string"},
                "path": {"type": "string"},
                "query": {"type": "string"},
                "max_hits": {"type": "integer", "minimum": 1, "maximum": max_hits},
                "context_lines": {"type": "integer", "minimum": 0, "maximum": max_context_lines},
            },
            "required": ["skill_key", "path", "query"],
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        capabilities=frozenset({ToolCapability.SKILL_RESOURCE}),
        externalizable_result=False,
        concurrency=ToolConcurrency.PARALLEL_READ,
        resource_key=skill_resource_key,
    )
