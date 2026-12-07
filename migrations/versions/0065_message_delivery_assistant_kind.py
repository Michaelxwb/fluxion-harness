"""Allow Run-generated assistant messages in message_delivery.

Schedule Draft previews are ordinary assistant messages, but on outbound IM surfaces they
must travel through the same message_delivery state machine as terminal / question pushes.
Add the `ASSISTANT` kind to the authoritative CHECK constraint.

The downgrade keeps the widened CHECK: deleting `ASSISTANT` rows would destroy the delivery
audit of messages that were already sent, and relabeling them would change how the previous
application renders them. The previous pump treats any non-TERMINAL / non-HUMAN_QUESTION
kind as a plain text message, so retaining the row is both lossless and behaviorally correct.
"""

from alembic import op

revision = "0065"
down_revision = "0064_human_input_index"
branch_labels = None
depends_on = None

SCHEMA = "runtime"
TABLE = "message_delivery"
CONSTRAINT = "kind"
KINDS = "kind IN ('TERMINAL','ARTIFACT','HUMAN_QUESTION','TASK_RESULT','ASSISTANT')"


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint(CONSTRAINT, TABLE, KINDS, schema=SCHEMA)


def downgrade() -> None:
    """No schema change: see the module docstring for why rows must survive a rollback."""
