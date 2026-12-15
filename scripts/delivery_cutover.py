"""One-shot delivery cutover: inventory legacy rows and hand off definite unsent targets.

Operational discipline (design §4):

- default is read-only inventory; `--apply` migrates only rows that are **definitely unsent**
  and still have their original active external route;
- a handoff writes `task.message_outbox` as `PREPARING` with the frozen route and cancels the
  legacy `task.task_delivery` row, so the old loop cannot send it twice;
- any ambiguity (missing/invalid/non-outbound route, non-terminal execution) blocks `--apply`;
- rerunning is idempotent: existing outbox/runtime facts cancel the legacy row without a new one;
- legacy `runtime.channel_notification` PENDING/DELIVERING rows are reported, never migrated
  blindly (the Runtime owns their verification).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import asyncpg
from muad_contracts import DeliveryRouteInput, delivery_target_key
from muad_contracts.enums import OUTBOUND_CHANNELS

TERMINAL_TASK_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})


@dataclass(slots=True)
class Inventory:
    tenants: list[str] = field(default_factory=list)
    legacy_pending: int = 0
    legacy_migrated: int = 0
    already_handed_over: int = 0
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
    rows = await conn.fetch(_LEGACY_ROWS, selected)
    result.legacy_pending = len(rows)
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
        target = delivery_target_key(route)
        handed_over = await _has_runtime_fact(
            conn,
            tenant_id=row["tenant_id"],
            execution_id=row["execution_id"],
            message_key=row["delivery_key"],
            target_key=target,
        ) or await _has_outbox(
            conn,
            tenant_id=row["tenant_id"],
            execution_id=row["execution_id"],
            message_key=row["delivery_key"],
            target_key=target,
        )
        if handed_over:
            result.already_handed_over += 1
            if apply:
                await _cancel_legacy(conn, row["id"])
            continue
        if apply:
            await _hand_over(conn, row, route, target)
            result.legacy_migrated += 1
    if apply:
        result.backfilled_superseded = await _backfill_superseded(conn, selected)
    result.ambiguous = _dedupe(result.ambiguous)
    return result


async def _backfill_superseded(
    conn: asyncpg.Connection, tenants: list[str]
) -> int:
    """为旧 cutover 已取消、但现在已有同 target 后继事实的行补显式标记。"""
    count = 0
    for row in await conn.fetch(_SUPERSEDED_CANDIDATES, tenants):
        route = _route(row["route_json"])
        if route is None or str(row["execution_status"]) not in TERMINAL_TASK_STATUSES:
            continue
        target = delivery_target_key(route)
        if not (
            await _has_runtime_fact(
                conn,
                tenant_id=row["tenant_id"],
                execution_id=row["execution_id"],
                message_key=row["delivery_key"],
                target_key=target,
            )
            or await _has_outbox(
                conn,
                tenant_id=row["tenant_id"],
                execution_id=row["execution_id"],
                message_key=row["delivery_key"],
                target_key=target,
            )
        ):
            continue
        await conn.execute(
            "UPDATE task.task_delivery SET superseded_at=now(), update_time=now() "
            "WHERE id=$1 AND status='CANCELLED' AND superseded_at IS NULL",
            row["id"],
        )
        count += 1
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


async def _has_runtime_fact(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    execution_id: uuid.UUID,
    message_key: str,
    target_key: str,
) -> bool:
    found = await conn.fetchval(
        "SELECT 1 FROM runtime.message_delivery WHERE tenant_id=$1 "
        "AND owner_type='TASK' AND owner_id=$2 AND message_key=$3 AND target_key=$4 "
        "AND NOT is_deleted LIMIT 1",
        tenant_id,
        execution_id,
        message_key,
        target_key,
    )
    return found is not None


async def _has_outbox(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    execution_id: uuid.UUID,
    message_key: str,
    target_key: str,
) -> bool:
    found = await conn.fetchval(
        "SELECT 1 FROM task.message_outbox WHERE tenant_id=$1 AND task_id=$2 "
        "AND message_key=$3 AND target_key=$4 AND NOT is_deleted LIMIT 1",
        tenant_id,
        execution_id,
        message_key,
        target_key,
    )
    return found is not None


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
