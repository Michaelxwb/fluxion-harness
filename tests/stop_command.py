"""Build the same original-message identity for direct Runtime HTTP tests."""
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TypedDict
from uuid import uuid4

from muad_contracts.im import StopCommand


def stop_command() -> StopCommand:
    return StopCommand(
        channel="IM", bot_id="bot", message_id=uuid4().hex,
        received_at=datetime.now(UTC), verify_only=False,
    )


class StopRequest(TypedDict):
    headers: dict[str, str]
    json: dict[str, object]


def stop_request(
    headers: Mapping[str, str], payload: Mapping[str, object], command: StopCommand | None = None
) -> StopRequest:
    original = command or stop_command()
    tenant = next(value for name, value in headers.items() if name.lower() == "x-tenant-id")
    return {
        "headers": {**headers, "Idempotency-Key": original.key(tenant)},
        "json": {**payload, "command": original.model_dump(mode="json")},
    }
