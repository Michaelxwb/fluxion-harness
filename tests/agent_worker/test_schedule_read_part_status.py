"""Task center file labels must use each attachment's part status, not the message status."""

from __future__ import annotations

from muad_agent_worker.application.schedule_read import _attachment_part_statuses


def test_attachment_part_statuses_prefers_per_part_delivered() -> None:
    result = {
        "result": {
            "parts": [
                {"kind": "TEXT", "ordinal": 0, "status": "DEGRADED"},
                {"kind": "ATTACHMENT", "ordinal": 1, "status": "DELIVERED"},
                {"kind": "ATTACHMENT", "ordinal": 2, "status": "DELIVERED"},
            ]
        }
    }

    assert _attachment_part_statuses(result, 2) == {1: "DELIVERED", 2: "DELIVERED"}


def test_attachment_part_statuses_accepts_json_text_and_ignores_out_of_range() -> None:
    text = (
        '{"result":{"parts":['
        '{"kind":"ATTACHMENT","ordinal":1,"status":"DEGRADED"},'
        '{"kind":"ATTACHMENT","ordinal":3,"status":"DELIVERED"},'
        '{"kind":"TEXT","ordinal":0,"status":"DELIVERED"}'
        "]}}"
    )

    assert _attachment_part_statuses(text, 2) == {1: "DEGRADED"}
    assert _attachment_part_statuses({"result": {}}, 2) == {}
    assert _attachment_part_statuses("not-json", 2) == {}
