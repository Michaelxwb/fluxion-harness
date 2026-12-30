"""Worker-only declarations. The execution owns all handlers and state."""

from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolHandler

RECORD_RESULT_TOOL = "record_result"
RECORD_RESULT_ALLOWLIST_KEY = f"PLATFORM:{RECORD_RESULT_TOOL}"
RESULT_STATUSES = ("no_change", "progress", "done", "blocked", "needs_attention")
LIST_OUTPUTS_TOOL = "list_outputs"
ASK_USER_TOOL = "ask_user"
ASK_USER_ALLOWLIST_KEY = "PLATFORM:ask_user"


def record_result_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=RECORD_RESULT_TOOL,
        description="Record the outcome of this unattended run.",
        input_schema={
            "type": "object",
            "required": ["status"],
            "properties": {
                "status": {
                    "type": "string",
                    "enum": list(RESULT_STATUSES),
                    "description": (
                        "Outcome of this unattended run. Use no_change when nothing changed; the "
                        "platform then suppresses the text message but still delivers attachments."
                    ),
                }
            },
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
    )


def list_outputs_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=LIST_OUTPUTS_TOOL,
        description=(
            "List the final deliverables registered for this execution. Use it when "
            "you need to verify the registration receipt or after resuming an "
            "execution. It does not deliver anything; the terminal outbox sends files."
        ),
        input_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        externalizable_result=False,
    )


def ask_user_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name=ASK_USER_TOOL,
        description=(
            "Ask the user for missing information or confirmation. The execution pauses at "
            "the end of this turn and resumes with the user's answer."
        ),
        input_schema={
            "type": "object",
            "required": ["question"],
            "properties": {
                "question": {"type": "string", "minLength": 1, "maxLength": 2000},
                "input_schema": {"type": "object"},
            },
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
    )
