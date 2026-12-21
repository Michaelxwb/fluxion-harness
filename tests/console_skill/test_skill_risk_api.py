"""TASK-009：Console 后端风险标记写入（非法 400）与改标审计。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_console_platform.application.audit_service import AuditActor
from muad_console_platform.application.dto import SkillUpdateRequest
from muad_console_platform.application.skill_service import (
    AUDIT_SKILL,
    SkillService,
    skill_list_item,
    skill_snapshot,
)
from muad_console_platform.infrastructure.models.control import Skill

pytestmark = pytest.mark.unit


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
        "risk_level": "normal",
        "current_artifact_id": None,
        "update_time": datetime.now(UTC),
    }
    base.update(overrides)
    return Skill(**base)  # type: ignore[arg-type]


class _FakeSkills:
    def __init__(self, row: Skill) -> None:
        self.row = row

    async def get(self, tenant_id: str, skill_id: uuid.UUID) -> Skill | None:
        return self.row


class _FakeSession:
    def __init__(self) -> None:
        self.flushed = 0

    async def flush(self) -> None:
        self.flushed += 1


class _FakeAudit:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record_config_change(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


def _service(row: Skill) -> tuple[SkillService, _FakeSession, _FakeAudit]:
    service = SkillService.__new__(SkillService)
    skills = _FakeSkills(row)
    session = _FakeSession()
    audit = _FakeAudit()
    service._skills = skills  # type: ignore[attr-defined]
    service._session = session  # type: ignore[attr-defined]
    service._audit = audit  # type: ignore[attr-defined]

    async def _detail(tenant_id: str, skill_id: uuid.UUID) -> Any:
        return SimpleNamespace(risk_level=row.risk_level)

    service.get_skill_detail = _detail  # type: ignore[method-assign]
    return service, session, audit


async def test_update_skill_rejects_invalid_risk_with_400() -> None:
    row = _skill_row(risk_level="normal")
    service, session, audit = _service(row)
    actor = AuditActor(account_id=uuid.uuid4(), source_ip="10.0.0.1", role="ADMIN")

    with pytest.raises(AppError) as exc:
        await service.update_skill(
            "t1", row.id, SkillUpdateRequest(risk_level="medium"), actor
        )

    assert str(exc.value.code) == ErrorCode.COMMON_BAD_REQUEST.value
    assert exc.value.data == {"field": "risk_level"}
    assert row.risk_level == "normal"
    assert session.flushed == 0
    assert audit.records == []


async def test_update_skill_marks_high_and_records_audit() -> None:
    row = _skill_row(risk_level="normal")
    service, session, audit = _service(row)
    actor = AuditActor(account_id=uuid.uuid4(), source_ip="10.0.0.2", role="ADMIN")

    await service.update_skill("t1", row.id, SkillUpdateRequest(risk_level="high"), actor)

    assert row.risk_level == "high"
    assert session.flushed == 1
    assert len(audit.records) == 1
    record = audit.records[0]
    assert record["resource_type"] == AUDIT_SKILL
    assert record["action"] == "UPDATE"
    assert record["actor"] is actor
    assert record["before"]["risk_level"] == "normal"
    assert record["after"]["risk_level"] == "high"


async def test_update_skill_explicit_null_keeps_risk_and_is_noop_for_field() -> None:
    row = _skill_row(risk_level="high")
    service, _, audit = _service(row)
    actor = AuditActor(account_id=uuid.uuid4(), role="ADMIN")

    await service.update_skill(
        "t1", row.id, SkillUpdateRequest.model_validate({"risk_level": None}), actor
    )

    assert row.risk_level == "high"
    assert audit.records[0]["after"]["risk_level"] == "high"


async def test_import_skill_rejects_invalid_risk_before_package_parse() -> None:
    service = SkillService.__new__(SkillService)
    actor = AuditActor(account_id=uuid.uuid4(), role="ADMIN")

    with pytest.raises(AppError) as exc:
        await service.import_skill(
            "t1",
            version=None,
            key="k",
            default_script=None,
            data=b"",
            actor=actor,
            risk_level="medium",
        )

    assert str(exc.value.code) == ErrorCode.COMMON_BAD_REQUEST.value
    assert exc.value.data == {"field": "risk_level"}


def test_risk_reading_defaults_high_when_missing() -> None:
    # 读取侧与执行侧（SkillExecutionRequest.__post_init__）同口径：缺失/非法一律 fail-safe 为 high。
    row = _skill_row(risk_level=None)  # type: ignore[arg-type]
    assert skill_list_item(row, None).risk_level == "high"
    assert skill_snapshot(row)["risk_level"] == "high"


async def test_builder_cannot_change_risk_level() -> None:
    """F14：risk_level 变更只允许 ADMIN，BUILDER 绕过 UI 直接调 API 也不行。"""
    row = _skill_row(risk_level="high")
    service, session, audit = _service(row)
    actor = AuditActor(account_id=uuid.uuid4(), role="BUILDER")

    with pytest.raises(AppError) as exc:
        await service.update_skill(
            "t1", row.id, SkillUpdateRequest(risk_level="normal"), actor
        )

    assert exc.value.code == ErrorCode.FORBIDDEN.value
    assert row.risk_level == "high"
    assert session.flushed == 0
    assert audit.records == []
