"""TASK-003: migrated head schema parity for new evidence/index/draft fields."""

from __future__ import annotations

from importlib import import_module

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.async_tool_datastores import async_tool_database as async_tool_database

pytestmark = pytest.mark.integration
TABLES = (
    "model_call_evidence",
    "canonical_event",
    "channel_notification",
    "channel_upload",
    "run_record",
    "tool_result_inbox",
    "memory_consolidation_job",
    "user_memory",
    "run_interrupt",
)


def _inspect(connection: sa.Connection, table: str) -> tuple[object, ...]:
    inspector = sa.inspect(connection)
    columns = sorted(
        (
            item["name"],
            str(item["type"]),
            item["nullable"],
            item["default"],
            getattr(item["type"], "timezone", None),
        )
        for item in inspector.get_columns(table, "runtime")
    )
    indexes = sorted(
        (
            item["name"],
            tuple(item["column_names"]),
            item["unique"],
            str(item.get("dialect_options", {}).get("postgresql_where", "")),
            str(item.get("dialect_options", {}).get("postgresql_include", "")),
        )
        for item in inspector.get_indexes(table, "runtime")
    )
    checks = sorted(
        (item["name"], item["sqltext"])
        for item in inspector.get_check_constraints(table, "runtime")
    )
    unique = sorted(
        (item["name"], tuple(item["column_names"]))
        for item in inspector.get_unique_constraints(table, "runtime")
    )
    primary = tuple(inspector.get_pk_constraint(table, "runtime")["constrained_columns"])
    return columns, indexes, checks, unique, primary


async def test_0070_runtime_schema_matches_orm_metadata(
    async_tool_database: AsyncEngine,
) -> None:
    models = import_module("muad_agent_runtime.infrastructure.models.runtime")
    import_module("muad_agent_runtime.infrastructure.models.async_tools")
    async with async_tool_database.begin() as connection:
        migrated = {
            table: await connection.run_sync(_inspect, table) for table in TABLES
        }
        await connection.execute(sa.text("DROP SCHEMA runtime CASCADE"))
        await connection.execute(sa.text("CREATE SCHEMA runtime"))
        await connection.run_sync(models.Base.metadata.create_all)
        created = {
            table: await connection.run_sync(_inspect, table) for table in TABLES
        }
    assert migrated == created


def test_0070_artifact_output_index_is_declared_on_orm_model() -> None:
    models = import_module("muad_agent_runtime.infrastructure.models.runtime")
    indexes = {index.name: index for index in models.Artifact.__table__.indexes}
    assert "uq_artifact_output_registration" in indexes
    index = indexes["uq_artifact_output_registration"]
    assert index.unique is True
    where = str(index.dialect_options["postgresql"]["where"])
    assert "artifact_type" in where and "OUTPUT" in where


async def test_0070_control_skill_draft_columns_match_orm(
    async_tool_database: AsyncEngine,
) -> None:
    control_models = import_module(
        "muad_console_platform.infrastructure.models.control"
    )
    draft_table = control_models.SkillDraft.__table__
    new_columns = (
        "test_lease_owner_token",
        "test_execution_id",
        "test_run_id",
        "test_lease_until",
    )
    async with async_tool_database.connect() as connection:
        rows = await connection.execute(
            sa.text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema='control' AND table_name='skill_draft'"
            )
        )
        actual = {str(row[0]): (str(row[1]), str(row[2])) for row in rows}
    for name in new_columns:
        assert name in actual
        assert actual[name][1] == "YES"
        assert name in draft_table.columns
        column = draft_table.columns[name]
        assert column.nullable is True
        if name in {"test_execution_id", "test_run_id"}:
            assert isinstance(column.type, sa.Uuid)
        elif name == "test_lease_until":
            assert isinstance(column.type, sa.DateTime) and column.type.timezone is True
        else:
            assert isinstance(column.type, sa.String)
    assert actual["test_execution_id"][0] == "uuid"
    assert actual["test_run_id"][0] == "uuid"
    assert actual["test_lease_until"][0] == "timestamp with time zone"
    assert actual["test_lease_owner_token"][0] == "character varying"


async def test_0070_evidence_indexes_are_minimal_partial_only(
    async_tool_database: AsyncEngine,
) -> None:
    async with async_tool_database.connect() as connection:
        indexes = (
            await connection.execute(
                sa.text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname='runtime' AND tablename='model_call_evidence'"
                )
            )
        ).all()
    by_name = {str(row[0]): str(row[1]) for row in indexes}
    assert set(by_name) == {
        "model_call_evidence_pkey",
        "ix_model_call_evidence_open",
        "ix_model_call_evidence_settled_retention",
    }
    assert "WHERE" in by_name["ix_model_call_evidence_open"]
    assert "ACTIVE" in by_name["ix_model_call_evidence_open"]
    assert "UNKNOWN" in by_name["ix_model_call_evidence_open"]
    assert "SETTLED" in by_name["ix_model_call_evidence_settled_retention"]
    assert "retention_until" in by_name["ix_model_call_evidence_settled_retention"]
    assert all("lease_until" not in definition for definition in by_name.values())
