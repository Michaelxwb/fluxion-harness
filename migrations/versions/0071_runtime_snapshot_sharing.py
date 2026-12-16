"""TASK-004: share immutable RuntimeSnapshot rows by tenant and full content hash.

Preflight compares every frozen content column for duplicate active rows; conflict aborts
before any data change. Duplicates are repointed in run_record/run_continuation/
memory_consolidation_job (including soft-deleted reference rows), then physically removed.
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
_CONTENT_COLUMNS = (
    "schema_version",
    "agent_revision",
    "model_revision",
    "agent_json",
    "model_json",
    "skill_catalog_json",
    "mcp_catalog_json",
    "policy_json",
    "prompt_template_version",
)
_REFERENCE_TABLES = ("run_record", "run_continuation", "memory_consolidation_job")


def _canonical(value: object) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _signature(row: sa.RowMapping) -> tuple[object, ...]:
    return tuple(
        row[name]
        if name in ("schema_version", "agent_revision", "model_revision", "prompt_template_version")
        else _canonical(row[name])
        for name in _CONTENT_COLUMNS
    )


def _preflight_groups(bind: sa.Connection) -> list[tuple[dict[str, object], list[object]]]:
    columns = ", ".join(("id", "tenant_id", "content_hash", "create_time", *_CONTENT_COLUMNS))
    rows = bind.execute(
        sa.text(
            f"SELECT {columns} FROM runtime.runtime_snapshot "
            "WHERE is_deleted = false "
            "ORDER BY tenant_id, content_hash, create_time, id"
        )
    ).mappings().all()
    groups: list[tuple[dict[str, object], list[object]]] = []
    active: dict[tuple[str, str], tuple[object, object, list[sa.RowMapping]]] | None = None
    for row in rows:
        key = (str(row["tenant_id"]), str(row["content_hash"]))
        signature = _signature(row)
        if active is not None and active[0] == key:
            if active[1] != signature:
                mismatched = [
                    name
                    for name, left, right in zip(_CONTENT_COLUMNS, active[1], signature, strict=True)
                    if left != right
                ]
                raise RuntimeError(
                    "runtime_snapshot preflight conflict: "
                    f"tenant_id={key[0]} content_hash={key[1]} "
                    f"columns={','.join(mismatched)} rows={active[2][0]['id']},{row['id']}"
                )
            active[2].append(row)
        else:
            active = (key, signature, [row])
            groups.append(({"tenant_id": key[0], "content_hash": key[1]}, active[2]))
    return groups


def _deduplicate(bind: sa.Connection) -> None:
    groups = _preflight_groups(bind)
    duplicate_map: list[dict[str, object]] = []
    for _key, rows in groups:
        canonical = rows[0]
        for duplicate in rows[1:]:
            duplicate_map.append(
                {"duplicate_id": duplicate["id"], "canonical_id": canonical["id"]}
            )
    bind.execute(
        sa.text(
            "CREATE TEMP TABLE runtime_snapshot_merge_map ("
            "duplicate_id uuid PRIMARY KEY, canonical_id uuid NOT NULL) ON COMMIT DROP"
        )
    )
    for start in range(0, len(duplicate_map), 500):
        bind.execute(
            sa.text(
                "INSERT INTO runtime_snapshot_merge_map (duplicate_id, canonical_id) "
                "VALUES (:duplicate_id, :canonical_id)"
            ),
            duplicate_map[start : start + 500],
        )
    for table in _REFERENCE_TABLES:
        expected = int(
            bind.execute(
                sa.text(
                    f"SELECT count(*) FROM runtime.{table} t "
                    "JOIN runtime_snapshot_merge_map m ON t.snapshot_id = m.duplicate_id"
                )
            ).scalar_one()
        )
        result = bind.execute(
            sa.text(
                f"UPDATE runtime.{table} t SET snapshot_id = m.canonical_id "
                "FROM runtime_snapshot_merge_map m WHERE t.snapshot_id = m.duplicate_id"
            )
        )
        if int(result.rowcount or 0) != expected:
            raise RuntimeError(
                f"runtime_snapshot repoint count mismatch: table={table} "
                f"expected={expected} updated={result.rowcount}"
            )
        remaining = int(
            bind.execute(
                sa.text(
                    f"SELECT count(*) FROM runtime.{table} t "
                    "JOIN runtime_snapshot_merge_map m ON t.snapshot_id = m.duplicate_id"
                )
            ).scalar_one()
        )
        if remaining:
            raise RuntimeError(
                f"runtime_snapshot repoint incomplete: table={table} remaining={remaining}"
            )
    deleted = bind.execute(
        sa.text(
            "DELETE FROM runtime.runtime_snapshot s USING runtime_snapshot_merge_map m "
            "WHERE s.id = m.duplicate_id"
        )
    )
    if int(deleted.rowcount or 0) != len(duplicate_map):
        raise RuntimeError(
            "runtime_snapshot duplicate delete mismatch: "
            f"expected={len(duplicate_map)} deleted={deleted.rowcount}"
        )


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "LOCK TABLE runtime.runtime_snapshot, runtime.run_record, "
            "runtime.run_continuation, runtime.memory_consolidation_job "
            "IN ACCESS EXCLUSIVE MODE"
        )
    )
    _deduplicate(bind)
    op.drop_constraint(
        "uq_runtime_snapshot_run_id", "runtime_snapshot", type_="unique", schema=RUNTIME
    )
    op.drop_index("ix_runtime_snapshot_content_hash", table_name="runtime_snapshot", schema=RUNTIME)
    op.drop_column("runtime_snapshot", "run_id", schema=RUNTIME)
    op.create_index(
        "uq_runtime_snapshot_tenant_content_hash",
        "runtime_snapshot",
        ["tenant_id", "content_hash"],
        unique=True,
        schema=RUNTIME,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index("ix_run_record_snapshot_id", "run_record", ["snapshot_id"], schema=RUNTIME)
    op.create_index(
        "ix_run_continuation_snapshot_id", "run_continuation", ["snapshot_id"], schema=RUNTIME
    )
    op.create_index(
        "ix_memory_job_snapshot_id", "memory_consolidation_job", ["snapshot_id"], schema=RUNTIME
    )


def downgrade() -> None:
    op.drop_index("ix_memory_job_snapshot_id", table_name="memory_consolidation_job", schema=RUNTIME)
    op.drop_index(
        "ix_run_continuation_snapshot_id", table_name="run_continuation", schema=RUNTIME
    )
    op.drop_index("ix_run_record_snapshot_id", table_name="run_record", schema=RUNTIME)
    op.drop_index(
        "uq_runtime_snapshot_tenant_content_hash", table_name="runtime_snapshot", schema=RUNTIME
    )
    op.add_column("runtime_snapshot", sa.Column("run_id", sa.Uuid(), nullable=True), schema=RUNTIME)
    op.execute(
        sa.text(
            "UPDATE runtime.runtime_snapshot s SET run_id = ("
            "SELECT r.id FROM runtime.run_record r "
            "WHERE r.tenant_id = s.tenant_id AND r.snapshot_id = s.id "
            "ORDER BY r.create_time, r.id LIMIT 1)"
        )
    )
    op.create_unique_constraint(
        "uq_runtime_snapshot_run_id", "runtime_snapshot", ["run_id"], schema=RUNTIME
    )
    op.create_index(
        "ix_runtime_snapshot_content_hash", "runtime_snapshot", ["content_hash"], schema=RUNTIME
    )
