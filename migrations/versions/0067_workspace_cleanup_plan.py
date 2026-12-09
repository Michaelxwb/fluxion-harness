"""Persist user-confirmed workspace cleanup manifests."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workspace_cleanup_plan",
        sa.Column("id", sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("is_deleted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("create_time", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("update_time", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("conversation_id", sa.Uuid, sa.ForeignKey("runtime.conversation.id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("agent_id", sa.Uuid, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("files", JSONB, nullable=False),
        sa.Column("results", JSONB, nullable=False),
        schema="runtime",
    )
    op.create_index("uq_workspace_cleanup_open", "workspace_cleanup_plan", ["conversation_id"],
                    unique=True, schema="runtime",
                    postgresql_where=sa.text("status = 'pending' AND is_deleted = false"))


def downgrade() -> None:
    op.drop_table("workspace_cleanup_plan", schema="runtime")
