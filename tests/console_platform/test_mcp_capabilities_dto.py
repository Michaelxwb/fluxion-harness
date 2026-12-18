"""Console 能力声明 DTO 与后端校验：role 合法、tool 在 catalog、同租户审核官唯一、路径简单。"""

from __future__ import annotations

import pytest
from muad_console_platform.application.dto import (
    McpCapabilityDTO,
    validate_capabilities,
)
from pydantic import ValidationError

VALID = {
    "role": "COMMAND_ADJUDICATOR",
    "tool": "judge",
    "request_map": {"cmd": "command"},
    "verdict_paths": {"decision": "data.decision", "reason": "data.reason"},
}


def test_valid_capability() -> None:
    cap = McpCapabilityDTO.model_validate(VALID)
    assert cap.role == "COMMAND_ADJUDICATOR"
    assert cap.tool == "judge"


def test_unknown_role_rejected() -> None:
    with pytest.raises(ValidationError):
        McpCapabilityDTO.model_validate({**VALID, "role": "SUPREME"})


def test_decision_required() -> None:
    with pytest.raises(ValidationError):
        McpCapabilityDTO.model_validate({**VALID, "verdict_paths": {"reason": "r"}})


def test_invalid_request_map_source_rejected() -> None:
    with pytest.raises(ValidationError):
        McpCapabilityDTO.model_validate({**VALID, "request_map": {"cmd": "unknown"}})


def test_invalid_dotted_path_rejected() -> None:
    with pytest.raises(ValidationError):
        McpCapabilityDTO.model_validate(
            {**VALID, "verdict_paths": {"decision": "a.b.c.d"}}
        )


def test_no_secret_field_allowed() -> None:
    with pytest.raises(ValidationError):
        McpCapabilityDTO.model_validate({**VALID, "secret": "leak"})


def test_validate_tool_must_be_in_catalog() -> None:
    cap = McpCapabilityDTO.model_validate(VALID)
    with pytest.raises(ValueError):
        validate_capabilities([cap], catalog_tool_names={"other"}, other_adjudicator_exists=False)


def test_validate_ok() -> None:
    cap = McpCapabilityDTO.model_validate(VALID)
    validate_capabilities([cap], catalog_tool_names={"judge"}, other_adjudicator_exists=False)


def test_validate_tenant_uniqueness() -> None:
    cap = McpCapabilityDTO.model_validate(VALID)
    with pytest.raises(ValueError):
        validate_capabilities([cap], catalog_tool_names={"judge"}, other_adjudicator_exists=True)


@pytest.mark.unit
def test_validate_creation_skips_tool_catalog() -> None:
    """创建期尚无工具目录：catalog=None 时不校验 tool，只校验 role/唯一性。"""
    cap = McpCapabilityDTO.model_validate(VALID)
    validate_capabilities([cap], catalog_tool_names=None, other_adjudicator_exists=False)


@pytest.mark.unit
def test_validate_creation_still_enforces_uniqueness() -> None:
    cap = McpCapabilityDTO.model_validate(VALID)
    with pytest.raises(ValueError):
        validate_capabilities([cap], catalog_tool_names=None, other_adjudicator_exists=True)
