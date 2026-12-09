import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, StandardColumnsMixin


class CleanupPlan(StandardColumnsMixin, Base):
    __tablename__ = "workspace_cleanup_plan"
    __table_args__ = (
        sa.Index("uq_workspace_cleanup_open", "conversation_id", unique=True,
                 postgresql_where=sa.text("status = 'pending' AND is_deleted = false")),
        {"schema": "runtime"},
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("runtime.conversation.id"))
    tenant_id: Mapped[str] = mapped_column(sa.String(64))
    user_id: Mapped[uuid.UUID]
    agent_id: Mapped[uuid.UUID]
    status: Mapped[str] = mapped_column(sa.String(16))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    results: Mapped[dict[str, str]] = mapped_column(JSONB)
