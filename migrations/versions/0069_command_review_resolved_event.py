"""Command review resolved event joins the conversation-history index (RULE-09).

`run_deadline` now emits `COMMAND_REVIEW_RESOLVED` when a pending command review
expires (deny-by-timeout). The history index only carries whitelisted event types,
so rebuild `ix_canonical_event_history` to include it; otherwise history/SSE cannot
surface the rejection.

Reversible: downgrade rebuilds the index without the new event type.
"""

import sqlalchemy as sa
from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None

RUNTIME = "runtime"
INDEX = "ix_canonical_event_history"
TABLE = "canonical_event"
COLUMNS = ["conversation_id", "seq"]

_BASE_TYPES = (
    "'USER_MESSAGE','ASSISTANT_MESSAGE','MEMORY_CONFIRMATION_RESOLVED',"
    "'HUMAN_INPUT_RESOLVED','TOOL_CALL','ASSISTANT_TURN','TOOL_TASK_ACCEPTED',"
    "'BACKGROUND_RESULT','TOOL_SUBMISSION_FAILED'"
)


def _recreate(where: str) -> None:
    op.drop_index(INDEX, table_name=TABLE, schema=RUNTIME)
    op.create_index(
        INDEX,
        TABLE,
        COLUMNS,
        schema=RUNTIME,
        postgresql_where=sa.text(where),
    )


def upgrade() -> None:
    _recreate(f"is_deleted = false AND event_type IN ({_BASE_TYPES},'COMMAND_REVIEW_RESOLVED')")


def downgrade() -> None:
    _recreate(f"is_deleted = false AND event_type IN ({_BASE_TYPES})")
