"""Bound receipt lookups to the small set of unconfirmed deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "0075"
down_revision = "0074"


def upgrade() -> None:
    op.create_index(
        "ix_message_delivery_unknown", "message_delivery", ["update_time", "id"], schema="runtime",
        postgresql_where=sa.text("status = 'UNKNOWN' AND is_deleted IS FALSE"),
    )


def downgrade() -> None:
    op.drop_index("ix_message_delivery_unknown", table_name="message_delivery", schema="runtime")
