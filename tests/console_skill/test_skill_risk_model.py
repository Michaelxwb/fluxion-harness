"""TASK-005：skill 风险标记模型（control.skill.risk_level）、DTO 校验与审计快照。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_console_platform.application.dto import SkillListItem, SkillUpdateRequest
from muad_console_platform.application.skill_service import (
    SkillService,
    skill_list_item,
    skill_snapshot,
)
from muad_console_platform.infrastructure.models.control import Skill
from pydantic import ValidationError


def _skill_row(**overrides: object) -> Skill:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "key": "s1",
        "name": "Skill 1",
        "description": "demo",
        "platform_label": None,
        "source": "ADMIN",
        "author": None,
        "owner_user_id": None,
        "user_scope": "ALL",
        "enabled": True,
        "risk_level": "high",
        "current_artifact_id": None,
        "update_time": datetime.now(UTC),
    }
    base.update(overrides)
    return Skill(**base)  # type: ignore[arg-type]


def test_skill_model_has_not_null_risk_level_default_normal() -> None:
    column = Skill.__table__.c.risk_level
    assert column.nullable is False
    assert getattr(column.type, "length", None) == 16
    assert column.server_default is not None
    assert "normal" in str(column.server_default.arg)


def test_skill_update_request_accepts_risk_level() -> None:
    assert SkillUpdateRequest(risk_level="high").risk_level == "high"
    assert SkillUpdateRequest(risk_level="normal").risk_level == "normal"
    assert SkillUpdateRequest().risk_level is None
    # 非法字符串由 SkillService 统一校验并返回 400（而非 Pydantic 422）。
    assert SkillUpdateRequest(risk_level="banana").risk_level == "banana"


def test_skill_list_item_requires_literal_risk_level() -> None:
    assert SkillListItem.model_fields["risk_level"].annotation is not None
    with pytest.raises(ValidationError):
        SkillListItem(
            id=uuid.uuid4(),
            key="s1",
            name="Skill 1",
            description="demo",
            platform_label=None,
            source="ADMIN",
            review_status="APPROVED",
            author=None,
            owner_user_id=None,
            user_scope="ALL",
            enabled=True,
            risk_level="banana",  # type: ignore[arg-type]
            current_artifact_id=None,
            update_time=datetime.now(UTC),
        )


def test_skill_snapshot_includes_risk_level_for_audit() -> None:
    row = _skill_row(risk_level="high")
    snapshot = skill_snapshot(row)
    assert snapshot["risk_level"] == "high"


def test_skill_list_item_includes_risk_level() -> None:
    row = _skill_row(risk_level="normal")
    item = skill_list_item(row, None)
    assert item.risk_level == "normal"


def test_validated_risk_level_defaults_normal_and_rejects_invalid() -> None:
    service = SkillService.__new__(SkillService)
    assert service._validated_risk_level(None) == "normal"
    assert service._validated_risk_level("") == "normal"
    assert service._validated_risk_level("high") == "high"
    assert service._validated_risk_level("normal") == "normal"
    with pytest.raises(AppError) as exc:
        service._validated_risk_level("banana")
    assert str(exc.value.code) == ErrorCode.COMMON_BAD_REQUEST.value
