from typing import Any

import sqlalchemy as sa
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.auth import ConsoleAccount, ConsoleSession
from muad_console_platform.infrastructure.models.control import (
    AgentDefinition,
    ModelDefinition,
    PlatformSetting,
    PlatformSettingIdempotency,
    ProjectPlatform,
    SharedCredentialRef,
    UserCredentialRef,
)
from sqlalchemy import inspect

from tests.schema_parity import column_diffs, foreign_key_diffs, primary_key_diffs

SCHEMA = "control"

EXPECTED_INDEXES: dict[str, tuple[str, ...]] = {
    "agent_definition": (
        "uq_agent_definition_tenant_key",
        "ix_agent_definition_model_enabled",
    ),
    "model_definition": ("uq_model_definition_tenant_key",),
    "project_platform": (
        "uq_project_platform_tenant_key",
        "ix_project_platform_adapter_key_enabled",
    ),
    "user_credential_ref": ("uq_user_credential_ref_user_platform",),
    "shared_credential_ref": (
        "uq_shared_credential_ref_platform_id",
        "ix_shared_credential_ref_platform_status",
    ),
    "console_account": ("uq_console_account_tenant_username",),
    "console_session": (
        "uq_console_session_token_hash",
        "ix_console_session_account_expires",
    ),
    "platform_setting": (
        "uq_platform_setting_tenant_revision",
        "ix_platform_setting_tenant_revision_desc",
    ),
    "platform_setting_idempotency": (
        "uq_platform_setting_idempotency_tenant_key_endpoint",
    ),
}


async def _reflect(table_name: str) -> dict[str, Any]:
    async with get_session_factory()() as session:
        connection = await session.connection()

        def probe(sync_connection: sa.Connection) -> dict[str, Any]:
            inspector = inspect(sync_connection)
            return {
                "columns": inspector.get_columns(table_name, schema=SCHEMA),
                "primary_key": inspector.get_pk_constraint(table_name, schema=SCHEMA),
                "foreign_keys": inspector.get_foreign_keys(table_name, schema=SCHEMA),
                "indexes": inspector.get_indexes(table_name, schema=SCHEMA),
            }

        return await connection.run_sync(probe)


def _index_diffs(orm_table: sa.Table, reflected: dict[str, Any]) -> list[str]:
    orm_indexes = {index.name: index for index in orm_table.indexes}
    db_indexes = {str(item["name"]): item for item in reflected["indexes"]}
    diffs: list[str] = []
    for name in EXPECTED_INDEXES[orm_table.name]:
        orm_index = orm_indexes.get(name)
        db_index = db_indexes.get(name)
        if orm_index is None:
            diffs.append(f"index {name} missing from ORM")
            continue
        if db_index is None:
            diffs.append(f"index {name} missing from database")
            continue
        if bool(orm_index.unique) != bool(db_index["unique"]):
            diffs.append(f"index {name} unique differs: orm={orm_index.unique} db={db_index['unique']}")
        orm_columns = [column.name for column in orm_index.columns]
        db_columns = [str(column) for column in db_index["column_names"]]
        if orm_columns != db_columns:
            diffs.append(f"index {name} columns differ: orm={orm_columns} db={db_columns}")
        orm_where = orm_index.dialect_options["postgresql"].get("where")
        db_options = db_index.get("dialect_options") or {}
        db_where = db_options.get("postgresql_where")
        if _normalize_predicate(orm_where) != _normalize_predicate(db_where):
            diffs.append(
                f"index {name} partial predicate differs: orm={orm_where!r} db={db_where!r}"
            )
    return diffs


def _normalize_predicate(where: Any) -> str | None:
    if where is None:
        return None
    text = str(where).lower().replace("(", " ").replace(")", " ")
    return " ".join(text.split())


def _compare(orm_table: sa.Table, reflected: dict[str, Any]) -> list[str]:
    diffs = column_diffs(orm_table, reflected["columns"])
    diffs.extend(primary_key_diffs(orm_table, reflected["primary_key"]))
    diffs.extend(foreign_key_diffs(orm_table, reflected["foreign_keys"]))
    diffs.extend(_index_diffs(orm_table, reflected))
    return diffs


async def test_agent_definition_schema_parity(database_guard: None) -> None:
    diffs = _compare(AgentDefinition.__table__, await _reflect("agent_definition"))
    assert not diffs, "agent_definition schema mismatch:\n" + "\n".join(diffs)


async def test_model_definition_schema_parity(database_guard: None) -> None:
    diffs = _compare(ModelDefinition.__table__, await _reflect("model_definition"))
    assert not diffs, "model_definition schema mismatch:\n" + "\n".join(diffs)


async def test_console_account_schema_parity(database_guard: None) -> None:
    diffs = _compare(ConsoleAccount.__table__, await _reflect("console_account"))
    assert not diffs, "console_account schema mismatch:\n" + "\n".join(diffs)


async def test_console_session_schema_parity(database_guard: None) -> None:
    diffs = _compare(ConsoleSession.__table__, await _reflect("console_session"))
    assert not diffs, "console_session schema mismatch:\n" + "\n".join(diffs)


async def test_project_platform_schema_parity(database_guard: None) -> None:
    diffs = _compare(ProjectPlatform.__table__, await _reflect("project_platform"))
    assert not diffs, "project_platform schema mismatch:\n" + "\n".join(diffs)


async def test_user_credential_ref_schema_parity(database_guard: None) -> None:
    diffs = _compare(UserCredentialRef.__table__, await _reflect("user_credential_ref"))
    assert not diffs, "user_credential_ref schema mismatch:\n" + "\n".join(diffs)


async def test_shared_credential_ref_schema_parity(database_guard: None) -> None:
    diffs = _compare(SharedCredentialRef.__table__, await _reflect("shared_credential_ref"))
    assert not diffs, "shared_credential_ref schema mismatch:\n" + "\n".join(diffs)


async def test_platform_setting_schema_parity(database_guard: None) -> None:
    diffs = _compare(PlatformSetting.__table__, await _reflect("platform_setting"))
    assert not diffs, "platform_setting schema mismatch:\n" + "\n".join(diffs)


async def test_platform_setting_idempotency_schema_parity(database_guard: None) -> None:
    diffs = _compare(
        PlatformSettingIdempotency.__table__, await _reflect("platform_setting_idempotency")
    )
    assert not diffs, "platform_setting_idempotency schema mismatch:\n" + "\n".join(diffs)
