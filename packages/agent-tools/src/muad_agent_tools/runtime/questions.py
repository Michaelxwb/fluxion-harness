from collections.abc import Mapping

from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolError, ToolHandler


def ask_user_definition(handler: ToolHandler) -> ToolDefinition:
    return ToolDefinition(
        name="ask_user",
        description=(
            "Pause and ask the user for information required to continue. Provide `options` "
            "(id + label) as suggestions when a few choices are likely; the interface adds "
            "position numbers, so write each label as the answer itself. Omit `options` for a "
            "free-form typed answer. The user may reply with a number, an option label, or "
            "their own answer: every non-empty reply is accepted and you must interpret it "
            "against the question. Set `multi_select` true when the user may pick several "
            "options at once. This channel does not accept an `input_schema`. After the "
            "answer is available, continue the original task with it. If the user defers or "
            "declines to answer now, acknowledge briefly and end this turn: the question is "
            "closed; do not repeat it and do not tell the user to send /stop. If the answer "
            "confirms a pending action, execute it immediately; do not ask for another "
            "confirmation."
        ),
        input_schema={
            "type": "object",
            "required": ["question"],
            "additionalProperties": False,
            "properties": {
                "question": {"type": "string", "minLength": 1, "maxLength": 1500},
                "options": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {
                        "type": "object",
                        "required": ["id", "label"],
                        "additionalProperties": False,
                        "properties": {
                            "id": {"type": "string", "minLength": 1, "maxLength": 64},
                            "label": {"type": "string", "minLength": 1, "maxLength": 200},
                        },
                    },
                },
                "multi_select": {"type": "boolean", "default": False},
            },
        },
        effect=ToolEffect.READ,
        handler=handler,
    )


def parse_options(raw: object) -> list[dict[str, str]]:
    """校验并规范化模型传入的候选：`[{id, label}]` → `[{id, label}]`，id 必须唯一。

    非法结构一律显式失败（不静默丢弃），否则用户会看到一张点不了的卡片。
    """
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise ToolError("COMMON_VALIDATION_ERROR", "options must be a non-empty array")
    if len(raw) > 10:
        raise ToolError("COMMON_VALIDATION_ERROR", "at most 10 options are allowed")
    parsed: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise ToolError("COMMON_VALIDATION_ERROR", "each option must be an object")
        option_id = item.get("id")
        label = item.get("label")
        if not isinstance(option_id, str) or not option_id.strip() or len(option_id) > 64:
            raise ToolError("COMMON_VALIDATION_ERROR", "each option needs a short id")
        if not isinstance(label, str) or not label.strip() or len(label) > 200:
            raise ToolError("COMMON_VALIDATION_ERROR", "each option needs a short label")
        option_id = option_id.strip()
        if option_id in seen:
            raise ToolError("COMMON_VALIDATION_ERROR", "option ids must be distinct")
        seen.add(option_id)
        parsed.append({"id": option_id, "label": label})
    return parsed


def parse_question(arguments: Mapping[str, object]) -> tuple[str, list[dict[str, str]], bool]:
    question = arguments.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 1500:
        raise ToolError("COMMON_VALIDATION_ERROR", "Provide a short question.")
    options = parse_options(arguments.get("options"))
    raw_multi_select = arguments.get("multi_select", False)
    if not isinstance(raw_multi_select, bool):
        raise ToolError("COMMON_VALIDATION_ERROR", "multi_select must be a boolean")
    return question, options, raw_multi_select
