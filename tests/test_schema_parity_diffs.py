import sqlalchemy as sa

from tests.schema_parity import column_diffs, foreign_key_diffs, primary_key_diffs


def test_schema_diffs_preserve_diagnostics_and_key_order() -> None:
    table = sa.Table(
        "item",
        sa.MetaData(),
        sa.Column("tenant", sa.Integer, primary_key=True),
        sa.Column("owner", sa.Integer, sa.ForeignKey("sample.owner.id"), primary_key=True),
        sa.Column("missing", sa.Integer),
    )
    assert column_diffs(
        table,
        [
            {"name": name, "type": sa.Integer(), "nullable": True, "default": None}
            for name in ("tenant", "owner", "extra")
        ],
    ) == [
        "columns only in ORM: ['missing']",
        "columns only in database: ['extra']",
        "column owner nullable differs: orm=False db=True",
        "column tenant nullable differs: orm=False db=True",
    ]
    assert primary_key_diffs(table, {"name": "pk", "constrained_columns": ["owner", "tenant"]}) == [
        "primary key differs: orm=['tenant', 'owner'] db=['owner', 'tenant']"
    ]
    assert foreign_key_diffs(
        table,
        [
            {
                "name": "fk",
                "constrained_columns": ["owner"],
                "referred_schema": "sample",
                "referred_table": "other",
                "referred_columns": ["id"],
            }
        ],
    ) == ["foreign keys differ: orm=[('owner', 'sample.owner.id')] db=[('owner', 'sample.other.id')]"]
