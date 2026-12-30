"""Preserve observed cache reads and dispatch evidence per attempt."""

import sqlalchemy as sa
from alembic import op

revision = "0074"
down_revision = "0073"


def upgrade() -> None:
    op.add_column("model_invocation_audit", sa.Column("cached_tokens", sa.Integer()), schema="runtime")
    op.add_column("model_invocation_audit", sa.Column("dispatched", sa.Boolean()), schema="runtime")


def downgrade() -> None:
    op.drop_column("model_invocation_audit", "dispatched", schema="runtime")
    op.drop_column("model_invocation_audit", "cached_tokens", schema="runtime")
