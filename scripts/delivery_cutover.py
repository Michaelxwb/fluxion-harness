"""One-shot delivery cutover: inventory legacy rows and hand off definite unsent targets.

Operational discipline (design §4):

- default is read-only inventory; `--apply` migrates only rows that are **definitely unsent**
  and still have their original active external route;
- a handoff writes `task.message_outbox` as `PREPARING` with the frozen route and cancels the
  legacy `task.task_delivery` row, so the old loop cannot send it twice;
- any ambiguity (missing/invalid/non-outbound route, non-terminal execution) blocks `--apply`
  before any write; read-only inventory reports the same backfill candidate count as apply;
- rerunning is idempotent: existing outbox/runtime facts cancel the legacy row without a new one;
- soft-deleted outbox identities are reported as ambiguous and block apply before writes;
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


_FACT_STATE_SQL = """
WITH keys AS (
    SELECT * FROM unnest($1::text[], $2::uuid[], $3::text[], $4::text[])
      AS k(tenant_id, execution_id, message_key, target_key)
), states AS (
    SELECT o.tenant_id, o.task_id AS execution_id, o.message_key, o.target_key,
           NOT o.is_deleted AS active, o.is_deleted AS deleted_outbox
    FROM task.message_outbox o
    JOIN keys k ON o.tenant_id = k.tenant_id AND o.task_id = k.execution_id
      AND o.message_key = k.message_key AND o.target_key = k.target_key
    WHERE o.tenant_id = ANY($1::text[])
    UNION ALL
    SELECT m.tenant_id, m.owner_id AS execution_id, m.message_key, m.target_key,
           true AS active, false AS deleted_outbox
    FROM runtime.message_delivery m
    JOIN keys k ON m.tenant_id = k.tenant_id AND m.owner_type = 'TASK'
      AND m.owner_id = k.execution_id AND m.message_key = k.message_key
      AND m.target_key = k.target_key
    WHERE m.tenant_id = ANY($1::text[]) AND NOT m.is_deleted
)
SELECT tenant_id, execution_id, message_key, target_key,
       bool_or(active) AS active, bool_or(deleted_outbox) AS deleted_outbox
FROM states
GROUP BY tenant_id, execution_id, message_key, target_key
"""

_HANDOVER_BATCH_SQL = """
WITH input AS (
    SELECT * FROM unnest(
        $1::uuid[], $2::text[], $3::uuid[], $4::text[], $5::text[], $6::text[], $7::uuid[]
    ) AS i(
        legacy_id, tenant_id, execution_id, message_key, target_key,
        route_json_text, outbox_id
    )
), inserted AS (
    INSERT INTO task.message_outbox
        (id, tenant_id, task_id, message_key, kind, target_key, route_json,
         payload_json, status, attempts, prepare_attempts, next_attempt_at)
    SELECT outbox_id, tenant_id, execution_id, message_key, 'TASK_RESULT', target_key,
           route_json_text::jsonb, '{}'::jsonb, 'PREPARING', 0, 0, now()
    FROM input
    ON CONFLICT (tenant_id, task_id, message_key, target_key) DO NOTHING
    RETURNING tenant_id, task_id AS execution_id, message_key, target_key
), cancelled AS (
    UPDATE task.task_delivery d
    SET status='CANCELLED', superseded_at=now(), update_time=now()
    FROM input i
    JOIN inserted ins
      ON ins.tenant_id=i.tenant_id AND ins.execution_id=i.execution_id
     AND ins.message_key=i.message_key AND ins.target_key=i.target_key
    WHERE d.id=i.legacy_id AND d.tenant_id=i.tenant_id AND d.status='PENDING'
    RETURNING d.id
)
SELECT
    (SELECT count(*) FROM inserted)::int AS inserted_count,
    (SELECT count(*) FROM cancelled)::int AS cancelled_count,
    COALESCE((
        SELECT array_agg(i.legacy_id)
        FROM input i
        WHERE NOT EXISTS (
            SELECT 1 FROM inserted ins
            WHERE ins.tenant_id=i.tenant_id AND ins.execution_id=i.execution_id
              AND ins.message_key=i.message_key AND ins.target_key=i.target_key
        )
    ), '{}'::uuid[]) AS conflict_ids
"""

_FactKey = tuple[str, uuid.UUID, str, str]
@dataclass(frozen=True, slots=True)
class _PendingCandidate:
    delivery_id: uuid.UUID
    tenant_id: str
    execution_id: uuid.UUID
    message_key: str
    target_key: str
    route_json: str

    @property
    def key(self) -> _FactKey:
        return (self.tenant_id, self.execution_id, self.message_key, self.target_key)


def _chunks[T](items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _parse_pending(
    rows: Sequence[Mapping[str, Any]], result: Inventory
) -> list[_PendingCandidate]:
    candidates: list[_PendingCandidate] = []
    for row in rows:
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
        candidates.append(
            _PendingCandidate(
                delivery_id=row["id"],
                tenant_id=str(row["tenant_id"]),
                execution_id=row["execution_id"],
                message_key=str(row["delivery_key"]),
                target_key=delivery_target_key(route),
                route_json=json.dumps(route.model_dump(mode="json"), ensure_ascii=False),
            )
        )
    return candidates


def _parse_backfill(
    rows: Sequence[Mapping[str, Any]],
) -> list[tuple[uuid.UUID, _FactKey]]:
    candidates: list[tuple[uuid.UUID, _FactKey]] = []
    for row in rows:
        route = _route(row["route_json"])
        if route is None or str(row["execution_status"]) not in TERMINAL_TASK_STATUSES:
            continue
        key: _FactKey = (
            str(row["tenant_id"]),
            row["execution_id"],
            str(row["delivery_key"]),
            delivery_target_key(route),
        )
        candidates.append((row["id"], key))
    return candidates


async def _fetch_fact_states(
    conn: asyncpg.Connection, keys: Sequence[_FactKey]
) -> tuple[set[_FactKey], set[_FactKey]]:
    active: set[_FactKey] = set()
    deleted: set[_FactKey] = set()
    unique_keys = list(dict.fromkeys(keys))
    for chunk in _chunks(unique_keys, CUTOVER_BATCH_SIZE):
        rows = await conn.fetch(
            _FACT_STATE_SQL,
            [key[0] for key in chunk],
            [key[1] for key in chunk],
            [key[2] for key in chunk],
            [key[3] for key in chunk],
        )
        for row in rows:
            key: _FactKey = (
                str(row["tenant_id"]),
                row["execution_id"],
                str(row["message_key"]),
                str(row["target_key"]),
            )
            if row["active"]:
                active.add(key)
            if row["deleted_outbox"]:
                deleted.add(key)
    return active, deleted


def _classify_pending(
    candidates: Sequence[_PendingCandidate],
    active: set[_FactKey],
    deleted: set[_FactKey],
    result: Inventory,
) -> tuple[list[uuid.UUID], list[_PendingCandidate]]:
    already_handed: list[uuid.UUID] = []
    handovers: list[_PendingCandidate] = []
    for candidate in candidates:
        if candidate.key in active:
            result.already_handed_over += 1
            already_handed.append(candidate.delivery_id)
        elif candidate.key in deleted:
            result.ambiguous.append(
                {
                    "delivery_id": str(candidate.delivery_id),
                    "tenant_id": candidate.tenant_id,
                    "execution_id": str(candidate.execution_id),
                    "reason": "deleted_outbox_conflict",
                }
            )
        else:
            handovers.append(candidate)
    return already_handed, handovers


async def _apply_pending(
    conn: asyncpg.Connection,
    already_handed: Sequence[uuid.UUID],
    handovers: Sequence[_PendingCandidate],
    result: Inventory,
) -> None:
    for chunk in _chunks(already_handed, CUTOVER_BATCH_SIZE):
        await conn.fetch(
            "UPDATE task.task_delivery SET status='CANCELLED', superseded_at=now(), "
            "update_time=now() WHERE id=ANY($1::uuid[]) AND status='PENDING' RETURNING id",
            list(chunk),
        )
    for chunk in _chunks(handovers, CUTOVER_BATCH_SIZE):
        batch = list(chunk)
        rows = await conn.fetch(
            _HANDOVER_BATCH_SQL,
            [item.delivery_id for item in batch],
            [item.tenant_id for item in batch],
            [item.execution_id for item in batch],
            [item.message_key for item in batch],
            [item.target_key for item in batch],
            [item.route_json for item in batch],
            [uuid.uuid4() for _ in batch],
        )
        if not rows:
            continue
        row = rows[0]
        result.legacy_migrated += int(row["inserted_count"] or 0)
        by_id = {item.delivery_id: item for item in batch}
        for legacy_id in row["conflict_ids"] or []:
            candidate = by_id.get(legacy_id)
            if candidate is not None:
                result.ambiguous.append(
                    {
                        "delivery_id": str(candidate.delivery_id),
                        "tenant_id": candidate.tenant_id,
                        "execution_id": str(candidate.execution_id),
                        "reason": "handover_conflict",
                    }
                )


async def _apply_superseded_backfill(
    conn: asyncpg.Connection, delivery_ids: Sequence[uuid.UUID]
) -> int:
    count = 0
    for chunk in _chunks(delivery_ids, CUTOVER_BATCH_SIZE):
        rows = await conn.fetch(
            "UPDATE task.task_delivery SET superseded_at=now(), update_time=now() "
            "WHERE id=ANY($1::uuid[]) AND status='CANCELLED' AND superseded_at IS NULL "
            "RETURNING id",
            list(chunk),
        )
        count += len(rows)
    return count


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
    pending = _parse_pending(pending_rows, result)
    backfill = _parse_backfill(cancelled_rows)
    fact_keys = [item.key for item in pending] + [key for _, key in backfill]
    active, deleted = await _fetch_fact_states(conn, fact_keys)
    backfill_ids = [delivery_id for delivery_id, key in backfill if key in active]
    result.superseded_candidates = len(backfill_ids)
    already_handed, handovers = _classify_pending(pending, active, deleted, result)
    result.ambiguous = _dedupe(result.ambiguous)
    if not apply or result.ambiguous:
        return result
    await _apply_pending(conn, already_handed, handovers, result)
    result.backfilled_superseded = await _apply_superseded_backfill(conn, backfill_ids)
    return result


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
