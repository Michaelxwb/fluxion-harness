"""Runtime metrics wrapper around the shared Skill invocation guard."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from muad_agent_core.skill import (
    CONTRACT_INVALID,
    CONTRACT_MISSING,
    SkillContractError,
)
from muad_agent_core.skill import (
    guard_skill_invocation as _guard_skill_invocation,
)

from ..metrics import SKILL_INVOCATION_GUARD_METRIC, record_outcome


def guard_skill_invocation(
    frontmatter: Mapping[str, Any] | None,
    *,
    input_data: Mapping[str, Any],
    argv: Sequence[str],
) -> None:
    """Validate the default entrypoint's contract and record the bounded outcome metric."""
    try:
        _guard_skill_invocation(frontmatter, input_data=input_data, argv=argv)
    except SkillContractError as exc:
        record_outcome(
            SKILL_INVOCATION_GUARD_METRIC, "FAILED", {"code": exc.reason}
        )
        raise
    record_outcome(SKILL_INVOCATION_GUARD_METRIC, "PASSED", {"code": "OK"})


__all__ = [
    "CONTRACT_INVALID",
    "CONTRACT_MISSING",
    "SkillContractError",
    "guard_skill_invocation",
]
