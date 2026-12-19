"""TASK-007: Task/HUMAN_QUESTION registration qualification rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from muad_agent_runtime.application.message_delivery_registration import (
    _Question,
    _TaskOwner,
    _validate_question,
    _validate_task_result,
)
from muad_api import AppError
from muad_contracts import MessageDeliveryEnqueueRequest

TASK = uuid.uuid4()
OWNER = uuid.uuid4()
AGENT = uuid.uuid4()
ROUTE = {"channel": "WECOM", "bot_id": "bot", "external_user_id": "user"}


def _request(kind: str = "TASK_RESULT", *, attachments: list[dict] | None = None):
    return MessageDeliveryEnqueueRequest.model_validate(
        {
            "tenant_id": "tenant-1",
            "owner_type": "TASK",
            "owner_id": str(TASK),
            "message_key": (
                f"human:{uuid.uuid4()}" if kind == "HUMAN_QUESTION" else f"execution:{TASK}:final"
            ),
            "kind": kind,
            "target_key": "WECOM:target",
            "route": ROUTE,
            "payload": {"text": "正文", "attachments": attachments or []},
        }
    )


def _owner(status: str) -> _TaskOwner:
    return _TaskOwner(actor_user_id=OWNER, agent_id=AGENT, status=status)


def _question(
    *,
    execution_id: uuid.UUID = TASK,
    owner_user_id: uuid.UUID = OWNER,
    agent_id: uuid.UUID = AGENT,
    status: str = "OPEN",
    deadline_at: datetime | None = None,
) -> _Question:
    return _Question(
        interaction_id=uuid.uuid4(),
        execution_id=execution_id,
        owner_user_id=owner_user_id,
        agent_id=agent_id,
        status=status,
        deadline_at=deadline_at or datetime.now(UTC) + timedelta(minutes=10),
        route_id=None,
        source_message_id=None,
    )


def test_terminal_task_accepts_only_text_for_failure_and_cancel() -> None:
    for status in ("FAILED", "CANCELLED"):
        _validate_task_result(owner=_owner(status), request=_request())
        with pytest.raises(AppError):
            _validate_task_result(
                owner=_owner(status),
                request=_request(
                    attachments=[
                        {
                            "storage_key": "x",
                            "kind": "DOCUMENT",
                            "media_type": "text/plain",
                            "size": 1,
                            "checksum": "sha256:" + "a" * 64,
                            "artifact_id": str(uuid.uuid4()),
                        }
                    ]
                ),
            )


def test_question_requires_live_task_and_no_attachments() -> None:
    request = _request("HUMAN_QUESTION")
    _validate_question(
        owner=_owner("WAITING_EXTERNAL"),
        question=_question(),
        request=request,
        now=datetime.now(UTC),
    )
    with pytest.raises(AppError):
        _validate_question(
            owner=_owner("COMPLETED"),
            question=_question(),
            request=request,
            now=datetime.now(UTC),
        )


def test_question_rejects_foreign_owner_expired_or_closed() -> None:
    now = datetime.now(UTC)
    request = _request("HUMAN_QUESTION")
    for question in (
        _question(execution_id=uuid.uuid4()),
        _question(owner_user_id=uuid.uuid4()),
        _question(agent_id=uuid.uuid4()),
        _question(status="ANSWERED"),
        _question(deadline_at=now - timedelta(seconds=1)),
    ):
        with pytest.raises(AppError):
            _validate_question(
                owner=_owner("WAITING_EXTERNAL"),
                question=question,
                request=request,
                now=now,
            )
