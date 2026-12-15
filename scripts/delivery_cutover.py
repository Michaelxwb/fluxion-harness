"""One-shot delivery cutover: inventory legacy rows and hand off definite unsent targets.

Operational discipline (design §4):

- default is read-only inventory; `--apply` migrates only rows that are **definitely unsent**
  and still have their original active external route;
- a handoff writes `task.message_outbox` as `PREPARING` with the frozen route and cancels the
  legacy `task.task_delivery` row, so the old loop cannot send it twice;
- any ambiguity (missing/invalid/non-outbound route, non-terminal execution) blocks `--apply`
  before any write; read-only inventory reports the same backfill candidate count as apply;
- rerunning is idempotent: existing outbox/runtime facts cancel the legacy row without a new one;
- cutover target facts are matched in bounded batches; database round trips grow with batches;
- legacy `runtime.channel_notification` PENDING/DELIVERING rows are reported, never migrated
  blindly (the Runtime owns their verification).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import asyncpg
from muad_contracts import DeliveryRouteInput, delivery_target_key
from muad_contracts.enums import OUTBOUND_CHANNELS

TERMINAL_TASK_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
CUTOVER_BATCH_SIZE = 500


@dataclass(slots=True)
class Inventory:
    tenants: list[str] = field(default_factory=list)
    legacy_pending: int = 0
    legacy_migrated: int = 0
    already_handed_over: int = 0
    superseded_candidates: int = 0
    backfilled_superseded: int = 0
    ambiguous: list[dict[str, Any]] = field(default_factory=list)
    notifications: dict[str, int] = field(default_factory=dict)
    outbox: dict[str, int] = field(default_factory=dict)
    runtime: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenants": self.tenants,
            "legacy_pending": self.legacy_pending,
            "legacy_migrated": self.legacy_migrated,
            "already_handed_over": self.already_handed_over,
            "superseded_candidates": self.superseded_candidates,
            "backfilled_superseded": self.backfilled_superseded,
            "ambiguous": self.ambiguous,
            "notifications": self.notifications,
            "outbox": self.outbox,
            "runtime": self.runtime,
        }


_LEGACY_ROWS = """
SELECT d.id, d.tenant_id, d.execution_id, d.delivery_key, r.route_json,
       e.status AS execution_status
FROM task.task_delivery d
JOIN task.task_execution e
  ON e.id = d.execution_id AND e.tenant_id = d.tenant_id AND NOT e.is_deleted
LEFT JOIN task.delivery_route r
  ON r.id = d.delivery_route_id AND r.tenant_id = d.tenant_id
 AND NOT r.is_deleted AND r.status = 'ACTIVE'
WHERE d.is_deleted = false AND d.status = 'PENDING' AND d.delivery_kind = 'PUSH'
  AND d.superseded_at IS NULL
  AND d.tenant_id = ANY($1::text[])
  AND d.delivery_key = 'execution:' || d.execution_id::text || ':final'
ORDER BY d.tenant_id, d.execution_id, d.id
"""

_SUPERSEDED_CANDIDATES = """
SELECT d.id, d.tenant_id, d.execution_id, d.delivery_key, r.route_json,
       e.status AS execution_status
FROM task.task_delivery d
JOIN task.task_execution e
  ON e.id = d.execution_id AND e.tenant_id = d.tenant_id AND NOT e.is_deleted
LEFT JOIN task.delivery_route r
  ON r.id = d.delivery_route_id AND r.tenant_id = d.tenant_id
WHERE d.is_deleted = false AND d.status = 'CANCELLED'
  AND d.superseded_at IS NULL AND d.delivery_kind = 'PUSH'
  AND d.tenant_id = ANY($1::text[])
  AND d.delivery_key = 'execution:' || d.execution_id::text || ':final'
ORDER BY d.tenant_id, d.execution_id, d.id
"""


async def _facts(conn: asyncpg.Connection, table: str, column: str, tenants: list[str]) -> dict[str, int]:
    rows = await conn.fetch(
        f"SELECT {column} AS status, count(*) AS total FROM {table} "
        f"WHERE tenant_id = ANY($1::text[]) GROUP BY {column}",
        tenants,
    )
    return {str(row["status"]): int(row["total"]) for row in rows}


_FACT_MATCH_SQL = """
WITH keys AS (
    SELECT * FROM unnest($1::text[], $2::uuid[], $3::text[], $4::text[])
      AS k(tenant_id, execution_id, message_key, target_key)
), matches AS (
    SELECT o.tenant_id, o.task_id AS execution_id, o.message_key, o.target_key
    FROM task.message_outbox o
    JOIN keys k ON o.tenant_id = k.tenant_id AND o.task_id = k.execution_id
      AND o.message_key = k.message_key AND o.target_key = k.target_key
    WHERE o.tenant_id = ANY($1::text[]) AND NOT o.is_deleted
    UNION ALL
    SELECT m.tenant_id, m.owner_id AS execution_id, m.message_key, m.target_key
    FROM runtime.message_delivery m
    JOIN keys k ON m.tenant_id = k.tenant_id AND m.owner_type = 'TASK'
      AND m.owner_id = k.execution_id AND m.message_key = k.message_key
      AND m.target_key = k.target_key
    WHERE m.tenant_id = ANY($1::text[]) AND NOT m.is_deleted
)
SELECT DISTINCT tenant_id, execution_id, message_key, target_key FROM matches
"""

_FactKey = tuple[str, uuid.UUID, str, str]


def _chunks(items: Sequence[_FactKey], size: int) -> Iterator[Sequence[_FactKey]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def _fetch_handed_over(
    conn: asyncpg.Connection, keys: Sequence[_FactKey]
) -> set[_FactKey]:
    found: set[_FactKey] = set()
    unique_keys = list(dict.fromkeys(keys))
    for chunk in _chunks(unique_keys, CUTOVER_BATCH_SIZE):
        rows = await conn.fetch(
            _FACT_MATCH_SQL,
            [key[0] for key in chunk],
            [key[1] for key in chunk],
            [key[2] for key in chunk],
            [key[3] for key in chunk],
        )
        for row in rows:
            found.add(
                (
                    str(row["tenant_id"]),
                    row["execution_id"],
                    str(row["message_key"]),
                    str(row["target_key"]),
                )
            )
    return found


async def inventory(
    conn: asyncpg.Connection,
    tenants: Iterable[str],
    *,
    apply: bool = False,
) -> Inventory:
    selected = sorted(set(tenants))
    result = Inventory(tenants=selected)
    result.notifications = await _facts(
        conn, "runtime.channel_notification", "delivery_state", selected
    )
    result.outbox = await _facts(conn, "task.message_outbox", "status", selected)
    result.runtime = await _facts(conn, "runtime.message_delivery", "status", selected)
    pending_rows = await conn.fetch(_LEGACY_ROWS, selected)
    cancelled_rows = await conn.fetch(_SUPERSEDED_CANDIDATES, selected)
    result.legacy_pending = len(pending_rows)

    pending_valid: list[tuple[Mapping[str, Any], DeliveryRouteInput, str]] = []
    fact_keys: list[_FactKey] = []
    for row in pending_rows:
        route = _route(row["route_json"])
        if route is None or str(row["execution_status"]) not in TERMINAL_TASK_STATUSES:
            result.ambiguous.append(
                {
                    "delivery_id": str(row["id"]),
                    "tenant_id": row["tenant_id"],
                    "execution_id": str(row["execution_id"]),
                    "reason": "route_or_execution",
                }
            )
            continue
        target = delivery_target_key(route)
        pending_valid.append((row, route, target))
        fact_keys.append(
            (str(row["tenant_id"]), row["execution_id"], str(row["delivery_key"]), target)
        )

    backfill_candidates: list[tuple[uuid.UUID, _FactKey]] = []
    for row in cancelled_rows:
        route = _route(row["route_json"])
        if route is None or str(row["execution_status"]) not in TERMINAL_TASK_STATUSES:
            continue
        target = delivery_target_key(route)
        key: _FactKey = (
            str(row["tenant_id"]),
            row["execution_id"],
            str(row["delivery_key"]),
            target,
        )
        backfill_candidates.append((row["id"], key))
        fact_keys.append(key)

    handed_over_keys = await _fetch_handed_over(conn, fact_keys)
    pending_actions: list[tuple[Mapping[str, Any], DeliveryRouteInput, str, bool]] = []
    for row, route, target in pending_valid:
        pending_key: _FactKey = (
            str(row["tenant_id"]),
            row["execution_id"],
            str(row["delivery_key"]),
            target,
        )
        handed_over = pending_key in handed_over_keys
        if handed_over:
            result.already_handed_over += 1
        pending_actions.append((row, route, target, handed_over))

    backfill_ids = [
        delivery_id
        for delivery_id, key in backfill_candidates
        if key in handed_over_keys
    ]
    result.superseded_candidates = len(backfill_ids)
    result.ambiguous = _dedupe(result.ambiguous)
    if not apply or result.ambiguous:
        return result

    for row, route, target, handed_over in pending_actions:
        if handed_over:
            await _cancel_legacy(conn, row["id"])
        else:
            await _hand_over(conn, row, route, target)
            result.legacy_migrated += 1
    result.backfilled_superseded = await _apply_superseded_backfill(conn, backfill_ids)
    return result


async def _apply_superseded_backfill(
    conn: asyncpg.Connection, delivery_ids: Sequence[uuid.UUID]
) -> int:
    count = 0
    for start in range(0, len(delivery_ids), CUTOVER_BATCH_SIZE):
        chunk = delivery_ids[start : start + CUTOVER_BATCH_SIZE]
        rows = await conn.fetch(
            "UPDATE task.task_delivery SET superseded_at=now(), update_time=now() "
            "WHERE id=ANY($1::uuid[]) AND status='CANCELLED' AND superseded_at IS NULL "
            "RETURNING id",
            chunk,
        )
        count += len(rows)
    return count


def _route(raw: object) -> DeliveryRouteInput | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, Mapping):
        return None
    try:
        route = DeliveryRouteInput.model_validate(dict(raw))
    except ValueError:
        return None
    return route if route.channel in OUTBOUND_CHANNELS else None


async def _hand_over(
    conn: asyncpg.Connection,
    row: Mapping[str, Any],
    route: DeliveryRouteInput,
    target_key: str,
) -> None:
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO task.message_outbox"
            " (id, tenant_id, task_id, message_key, kind, target_key, route_json,"
            "  payload_json, status, attempts, prepare_attempts, next_attempt_at)"
            " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,$6::jsonb,'{}'::jsonb,"
            "         'PREPARING',0,0,now())"
            " ON CONFLICT (tenant_id, task_id, message_key, target_key) DO NOTHING",
            uuid.uuid4(),
            row["tenant_id"],
            row["execution_id"],
            row["delivery_key"],
            target_key,
            json.dumps(route.model_dump(mode="json"), ensure_ascii=False),
        )
        await _cancel_legacy(conn, row["id"])


async def _cancel_legacy(conn: asyncpg.Connection, delivery_id: uuid.UUID) -> None:
    await conn.execute(
        "UPDATE task.task_delivery SET status='CANCELLED', superseded_at=now(), "
        "update_time=now() WHERE id=$1 AND status='PENDING'",
        delivery_id,
    )


def _dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = (item["delivery_id"], item["reason"])
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--tenant", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    async def run() -> int:
        conn = await asyncpg.connect(args.dsn)
        try:
            report = await inventory(conn, args.tenant, apply=args.apply)
        finally:
            await conn.close()
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
        if args.apply and report.ambiguous:
            return 2
        return 0

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
