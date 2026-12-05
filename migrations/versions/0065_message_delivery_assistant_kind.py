"""Allow Run-generated assistant messages in message_delivery.

Schedule Draft previews are ordinary assistant messages, but on outbound IM surfaces they
must travel through the same message_delivery state machine as terminal / question pushes.
Add the `ASSISTANT` kind to the authoritative CHECK constraint.
"""

from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

SCHEMA = "runtime"
TABLE = "message_delivery"
CONSTRAINT = "kind"
OLD_KINDS = "kind IN ('TERMINAL','ARTIFACT','HUMAN_QUESTION','TASK_RESULT')"
NEW_KINDS = "kind IN ('TERMINAL','ARTIFACT','HUMAN_QUESTION','TASK_RESULT','ASSISTANT')"


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint(CONSTRAINT, TABLE, NEW_KINDS, schema=SCHEMA)


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT, TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint(CONSTRAINT, TABLE, OLD_KINDS, schema=SCHEMA)
