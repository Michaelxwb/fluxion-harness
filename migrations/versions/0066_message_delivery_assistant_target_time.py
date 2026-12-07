"""Bound the Draft delivery order check to one route and a receipt time range."""

import sqlalchemy as sa
from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

INDEX = "ix_message_delivery_assistant_target_time"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS runtime.{INDEX}")
        op.create_index(
            INDEX,
            "message_delivery",
            ["tenant_id", "target_key", "delivered_at"],
            schema="runtime",
            postgresql_concurrently=True,
            postgresql_where=sa.text(
                "is_deleted IS FALSE AND kind = 'ASSISTANT' AND "
                "(delivered_at IS NOT NULL OR status IN ('DELIVERING','UNKNOWN'))"
            ),
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            INDEX, table_name="message_delivery", schema="runtime",
            postgresql_concurrently=True,
        )
