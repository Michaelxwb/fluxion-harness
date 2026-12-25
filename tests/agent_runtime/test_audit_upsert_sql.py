"""回归：审计 upsert 的 ON CONFLICT SET/WHERE 必须用无 schema 的两段表限定名。

- 带 schema 的 `runtime.tool_call_audit.<col>` 会被 PostgreSQL 解析成三段名并报
  `missing FROM-clause entry`（ProgrammingError）；
- 裸列名（如 `diagnostic_json`、`status`）又会与 `excluded` 的同名列冲突，
  报 `column reference ... is ambiguous`（AmbiguousColumnError）。
正确形式是 `tool_call_audit.<col>`。这里只编译语句，不需要数据库。
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from muad_agent_runtime.application.audit_batcher import (
    _TABLE_MODELS,
    AuditEntry,
    _entry_values,
    _update_assignment,
)
from sqlalchemy.dialects.postgresql import dialect as pg_dialect
from sqlalchemy.dialects.postgresql import insert as pg_insert


def _entry() -> AuditEntry:
    return AuditEntry(
        table="tool_call_audit",
        entry_id=uuid.uuid4(),
        values={
            "tenant_id": "tenant",
            "run_id": uuid.uuid4(),
            "tool_call_id": "call-1",
            "tool_name": "bash",
            "status": "PENDING_REVIEW",
            "diagnostic_json": {"adjudication": {"decision": "allow"}},
            "risk_level": "normal",
            "adjudication_decision": "allow",
        },
        conflict_elements=("run_id", "tool_call_id"),
        conflict_where="run_id IS NOT NULL AND is_deleted = false",
        update_columns=("status", "diagnostic_json", "risk_level", "adjudication_decision"),
        update_where="tool_call_audit.status = 'PENDING_REVIEW'",
        preserve_json_keys=(("diagnostic_json", "adjudication"),),
    )


def test_on_conflict_set_qualifies_target_columns_without_schema() -> None:
    entry = _entry()
    table = _TABLE_MODELS[entry.table]
    base = pg_insert(table).values([_entry_values(entry)])
    stmt = base.on_conflict_do_update(
        index_elements=list(entry.conflict_elements),
        index_where=sa.text(entry.conflict_where),
        where=sa.text(entry.update_where),
        set_=_update_assignment(base.excluded, entry),
    ).returning(table.id)

    sql = str(stmt.compile(dialect=pg_dialect()))
    # RETURNING 里的 schema 限定是合法的，只需检查 ON CONFLICT 段。
    conflict_clause = sql.split("ON CONFLICT", 1)[1].split("RETURNING", 1)[0]
    assert "runtime.tool_call_audit." not in conflict_clause
    # 目标行引用必须是两段限定名，否则 PostgreSQL 报 ambiguous。
    assert "tool_call_audit.diagnostic_json ->" in conflict_clause
    assert "tool_call_audit.status = 'PENDING_REVIEW'" in conflict_clause
