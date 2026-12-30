"""Pure comparisons of model columns and keys against SQLAlchemy inspection results."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine.interfaces import (
    ReflectedColumn,
    ReflectedForeignKeyConstraint,
    ReflectedPrimaryKeyConstraint,
)


def column_diffs(orm_table: sa.Table, columns: Sequence[ReflectedColumn]) -> list[str]:
    orm_columns = {column.name: column for column in orm_table.columns}
    db_columns = {str(item["name"]): item for item in columns}
    diffs: list[str] = []
    only_orm = sorted(orm_columns.keys() - db_columns.keys())
    only_db = sorted(db_columns.keys() - orm_columns.keys())
    if only_orm:
        diffs.append(f"columns only in ORM: {only_orm}")
    if only_db:
        diffs.append(f"columns only in database: {only_db}")
    for name in sorted(orm_columns.keys() & db_columns.keys()):
        orm_nullable = bool(orm_columns[name].nullable)
        db_nullable = bool(db_columns[name]["nullable"])
        if orm_nullable != db_nullable:
            diffs.append(f"column {name} nullable differs: orm={orm_nullable} db={db_nullable}")
    return diffs


def primary_key_diffs(orm_table: sa.Table, primary_key: ReflectedPrimaryKeyConstraint) -> list[str]:
    orm_pk = [column.name for column in orm_table.primary_key.columns]
    db_pk = [str(column) for column in primary_key["constrained_columns"]]
    return [] if orm_pk == db_pk else [f"primary key differs: orm={orm_pk} db={db_pk}"]


def foreign_key_diffs(
    orm_table: sa.Table, foreign_keys: Sequence[ReflectedForeignKeyConstraint]
) -> list[str]:
    orm_keys = sorted((fk.parent.name, fk.target_fullname) for fk in orm_table.foreign_keys)
    db_keys = sorted(
        (
            str(item["constrained_columns"][0]),
            f"{item['referred_schema']}.{item['referred_table']}.{item['referred_columns'][0]}",
        )
        for item in foreign_keys
    )
    return [] if orm_keys == db_keys else [f"foreign keys differ: orm={orm_keys} db={db_keys}"]
