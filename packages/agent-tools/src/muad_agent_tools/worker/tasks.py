"""Read-only task summaries for the scheduled execution's creator and agent."""

from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolHandler

MAX_LIST_TASKS = 20


def task_read_definitions(
    *,
    list_tasks: ToolHandler,
    get_task: ToolHandler,
) -> tuple[ToolDefinition, ToolDefinition]:
    return (
        ToolDefinition(
            name="list_tasks",
            description=(
                "List this creator's recent tasks (bounded, newest first). Use it to inspect "
                "previous scheduled executions; task summaries only."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_TASKS},
                },
                "additionalProperties": False,
            },
            handler=list_tasks,
            effect=ToolEffect.READ,
        ),
        ToolDefinition(
            name="get_task",
            description=("Read one task by id, scoped to this creator and agent. Returns a bounded summary."),
            input_schema={
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
                "additionalProperties": False,
            },
            handler=get_task,
            effect=ToolEffect.READ,
        ),
    )
