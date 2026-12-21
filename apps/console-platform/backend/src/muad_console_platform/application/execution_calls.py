"""Root execution call evidence used by diagnosis and every report format."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Calls:
    models: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    incomplete: bool = False


def _elapsed(start: object, end: object) -> int | None:
    if not start or not end:
        return None
    try:
        delta = datetime.fromisoformat(str(end)) - datetime.fromisoformat(str(start))
    except (ValueError, TypeError):
        return None
    return max(0, int(delta.total_seconds() * 1000))


def _completed(event: dict[str, Any], payload: Mapping[str, Any], start: object) -> dict[str, Any]:
    outcome = payload.get("outcome")
    row = dict(payload)
    if isinstance(outcome, Mapping):
        row.update(outcome)
    row.update(
        id=event.get("id") or f"{event['entity_id']}:{event['seq']}",
        task_id=event["entity_id"],
        seq=event["seq"],
        create_time=event.get("create_time"),
        model=payload.get("model_id"),
        latency_ms=_elapsed(start, event.get("create_time")),
        status=payload.get("status") or "COMPLETED",
    )
    return row


def task_calls(root: str, events: tuple[dict[str, Any], ...]) -> Calls:
    models: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    seen: set[int] = set()
    starts: dict[tuple[str, str], object] = {}
    incomplete = not events
    for event in events:
        kind = event.get("event_type")
        if kind not in ("MODEL_CALL", "TOOL_CALL") or str(event.get("entity_id")) != root:
            continue
        seq = event.get("seq")
        payload = event.get("payload_json")
        if not isinstance(seq, int) or not isinstance(payload, Mapping):
            incomplete = True
            continue
        if seq in seen:
            continue
        seen.add(seq)
        key = (kind, str(payload.get("tool_call_id") or payload.get("model_id")))
        if payload.get("state") == "STARTED":
            starts[key] = event.get("create_time")
        elif payload.get("state") == "COMPLETED":
            rows = models if kind == "MODEL_CALL" else tools
            rows.append(_completed(event, payload, starts.pop(key, None)))
        else:
            incomplete = True
    return Calls(tuple(models), tuple(tools), incomplete or bool(starts))
