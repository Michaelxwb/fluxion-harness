"""Task center file labels must use each attachment's part status, not the message status."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

from muad_agent_worker.application.schedule_read import ScheduleReadService, _attachment_part_results
from muad_agent_worker.infrastructure.models.task import TaskExecution
from sqlalchemy.ext.asyncio import AsyncSession


def test_attachment_part_results_prefers_per_part_delivered() -> None:
    result = {
        "result": {
            "parts": [
                {"kind": "TEXT", "ordinal": 0, "status": "DEGRADED"},
                {"kind": "ATTACHMENT", "ordinal": 1, "status": "DELIVERED"},
                {"kind": "ATTACHMENT", "ordinal": 2, "status": "DELIVERED"},
            ]
        }
    }

    assert _attachment_part_results(result, 2) == {1: ("DELIVERED", None), 2: ("DELIVERED", None)}


def test_attachment_part_results_accepts_json_text_and_ignores_out_of_range() -> None:
    text = (
        '{"result":{"parts":['
        '{"kind":"ATTACHMENT","ordinal":1,"status":"DEGRADED"},'
        '{"kind":"ATTACHMENT","ordinal":3,"status":"DELIVERED"},'
        '{"kind":"TEXT","ordinal":0,"status":"DELIVERED"}'
        "]}}"
    )

    assert _attachment_part_results(text, 2) == {1: ("DEGRADED", None)}
    assert _attachment_part_results({"result": {}}, 2) == {}
    assert _attachment_part_results("not-json", 2) == {}


async def test_attachment_receipts_keep_errors_local_to_each_file() -> None:
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    payload = {"attachments": [{"artifact_id": str(a)} for a in (first, second, third)]}
    parts = [
        {"kind": "ATTACHMENT", "ordinal": 1, "status": "DELIVERED"},
        {"kind": "ATTACHMENT", "ordinal": 2, "status": "UNKNOWN", "reason_code": "ACK_MISSING"},
        {"kind": "ATTACHMENT", "ordinal": 3, "status": "FAILED"},
    ]
    row = SimpleNamespace(
        target_key="target", route_json={"channel": "WECOM"}, payload_json=payload,
        status="UNKNOWN", last_error_code="IM_DELIVERY_OUTCOME_UNKNOWN", fallback_url=None,
        delivery_result={"result": {"parts": parts}},
    )
    session = create_autospec(AsyncSession, instance=True)
    session.scalars.return_value = Mock()
    session.scalars.return_value.all.return_value = []
    session.execute.return_value = Mock()
    session.execute.return_value.all.return_value = [row]
    service = ScheduleReadService(session)
    task = TaskExecution(id=uuid.uuid4(), tenant_id="test-tenant")
    refs = await service._artifact_deliveries(task, [])
    assert [(refs[a][0].status, refs[a][0].error_code) for a in (first, second, third)] == [
        ("DELIVERED", None), ("UNKNOWN", "ACK_MISSING"), ("FAILED", None),
    ]
    row.delivery_result = None
    row.status = "FAILED"
    row.last_error_code = "DELIVERY_ATTEMPTS_EXHAUSTED"
    refs = await service._artifact_deliveries(task, [])
    assert all(refs[a][0].error_code == "DELIVERY_ATTEMPTS_EXHAUSTED" for a in (first, second, third))
