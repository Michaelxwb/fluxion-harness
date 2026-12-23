"""Reply-language policy shared by interactive Runs and scheduled AGENTIC tasks.

The platform default is not always the effective default: an explicit user
memory preference (``PREFERENCE/language``) overrides it until the current
message asks for another language.  Both the Runtime prompt path and the
Worker scheduled path call these functions, so the priority is defined once.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from muad_contracts.i18n import normalize_locale

from .selection import MemoryRecord

# Only complete affirmative clauses qualify. Mask examples before splitting: a
# sentence boundary inside a quote or a code block must not create a command.
_EXAMPLES = re.compile(
    r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|`[^`]*(?:`|\Z)|"
    r'"[^"]*(?:"|\Z)|(?<!\w)\'[^\']*\'|“[^”]*(?:”|\Z)|‘[^’]*(?:’|\Z)|'
    r"「[^」]*(?:」|\Z)|『[^』]*(?:』|\Z)|^[ \t]*>[^\n]*",
    re.DOTALL | re.MULTILINE,
)
_CLAUSES = re.compile(r"[。！？.!?，,；;\n]+")
_CHINESE_REQUEST = re.compile(
    r"(?:(?:本次|这次|本轮|这轮|接下来)\s*)?"
    r"(?:(?:请你?|麻烦你?|能否|能不能|可以)\s*)?"
    r"(?P<use>使用|改用|用|以)?\s*(?P<language>简体中文|中文|汉语|英文|英语)\s*"
    r"(?P<reply>(?:来|进行)?(?:回答|回复|答复|作答|输出|回应|解答)"
    r"(?:我|这个问题|本次结果|结果|一下)?(?:吧|吗)?)?"
)
_ENGLISH_REQUEST = re.compile(
    r"(?:(?:can|could|would|will) you |i want you to )?(?:please )?"
    r"(?:(?:reply|respond|answer|write|speak) (?:to me )?in |use )"
    r"(?P<language>english|(?:simplified )?chinese)"
    r"(?: (?:for (?:your|the|this) (?:reply|response|answer)|please|only))?",
    re.IGNORECASE,
)


def _requested_locale(clause: str) -> str | None:
    clause = " ".join(clause.split())
    match = _CHINESE_REQUEST.fullmatch(clause)
    if match and (match["use"] or match["reply"]):
        return "en-US" if match["language"] in {"英文", "英语"} else "zh-CN"
    match = _ENGLISH_REQUEST.fullmatch(clause)
    if match:
        return "en-US" if match["language"].lower() == "english" else "zh-CN"
    return None


def explicit_reply_locale(text: str, *, option_labels: tuple[str, ...] = ()) -> str | None:
    """Read only the current user's own words, never the prompt or conversation.

    A frozen label can itself be a directive or contain punctuation. Exclude
    whole selections before splitting out any independently added instruction.
    This projection never changes the answer delivered to the agent.
    """
    labels = {label.strip() for label in option_labels}
    if text.strip() in labels:
        return None
    remaining = "\n".join(line for line in text.splitlines() if line.strip() not in labels)
    requested: set[str] = set()
    for clause in _CLAUSES.split(_EXAMPLES.sub("\ufffc", remaining)):
        clause = clause.strip()
        if not clause or clause in labels:
            continue
        locale = _requested_locale(clause)
        if locale:
            requested.add(locale)
    return requested.pop() if len(requested) == 1 else None


def memory_language(records: Iterable[MemoryRecord]) -> str | None:
    """Return the first valid ``PREFERENCE/language`` value in selection order.

    Selection already resolves cardinality and priority; this function only
    projects the chosen record into the canonical locale.  Invalid or
    non-language records are ignored instead of being guessed.
    """
    for record in records:
        if record.memory_kind != "PREFERENCE" or record.predicate.lower() != "language":
            continue
        content = record.content
        value = content.get("value") if isinstance(content, dict) else None
        normalized = normalize_locale(value if isinstance(value, str) else None)
        if normalized is not None:
            return normalized
    return None


def resolve_reply_locale(
    platform_locale: str | None,
    memory_locale: str | None,
) -> str | None:
    """Resolve the effective default reply locale: memory > platform.

    A ``None`` result means neither source supplied a supported locale; the
    prompt builder then omits the language section (old/unknown executions).
    """
    return normalize_locale(memory_locale) or normalize_locale(platform_locale)


__all__ = ["explicit_reply_locale", "memory_language", "resolve_reply_locale"]
