"""One rendered-value guard for a Skill's declared default entrypoint."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from muad_agent_core.skill import SkillInvocationError, validate_skill_invocation
from muad_contracts import SkillInvocationContract
from pydantic import ValidationError

from ..metrics import SKILL_INVOCATION_GUARD_METRIC, record_outcome

CONTRACT_MISSING = "CONTRACT_MISSING"
CONTRACT_INVALID = "CONTRACT_INVALID"


class SkillContractError(ValueError):
    """A contract problem the caller translates into its own tool error."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        detail: Mapping[str, Any],
        retryable: bool,
    ) -> None:
        self.message = message
        self.reason = reason
        self.detail = dict(detail)
        self.retryable = retryable
        super().__init__(message)


def guard_skill_invocation(
    frontmatter: Mapping[str, Any] | None,
    *,
    input_data: Mapping[str, Any],
    argv: Sequence[str],
) -> None:
    """Validate the default entrypoint's declared channel and rendered values.

    Executable Skills must carry a contract; a missing or invalid declaration is a
    permanent package problem, while a rejected value is correctable by the model.
    """
    raw = frontmatter.get("invocation_contract") if isinstance(frontmatter, Mapping) else None
    if raw is None:
        record_outcome(
            SKILL_INVOCATION_GUARD_METRIC, "FAILED", {"code": CONTRACT_MISSING}
        )
        raise SkillContractError(
            "Skill invocation contract is missing; re-import the Skill",
            reason=CONTRACT_MISSING,
            detail={"reason": CONTRACT_MISSING, "repair": "REIMPORT_SKILL"},
            retryable=False,
        )
    try:
        contract = SkillInvocationContract.model_validate(raw)
    except ValidationError as exc:
        record_outcome(
            SKILL_INVOCATION_GUARD_METRIC, "FAILED", {"code": CONTRACT_INVALID}
        )
        raise SkillContractError(
            "Skill invocation contract is invalid; re-import the Skill",
            reason=CONTRACT_INVALID,
            detail={"reason": CONTRACT_INVALID, "repair": "REIMPORT_SKILL"},
            retryable=False,
        ) from exc
    try:
        validate_skill_invocation(
            contract,
            input_data=input_data,
            argv=argv,
            phase="rendered",
        )
    except SkillInvocationError as exc:
        record_outcome(
            SKILL_INVOCATION_GUARD_METRIC, "FAILED", {"code": exc.reason}
        )
        raise SkillContractError(
            f"{exc.field}: {exc.reason}",
            reason=exc.reason,
            detail=exc.as_detail(),
            retryable=True,
        ) from exc
    record_outcome(SKILL_INVOCATION_GUARD_METRIC, "PASSED", {"code": "OK"})


__all__ = [
    "CONTRACT_INVALID",
    "CONTRACT_MISSING",
    "SkillContractError",
    "guard_skill_invocation",
]
