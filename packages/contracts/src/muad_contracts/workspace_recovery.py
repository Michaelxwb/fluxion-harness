from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RecoveryAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["list", "preview", "confirm", "cancel", "recount"]
    select_zip: bool = False
    directory: str = Field(default=".", max_length=4096)
    paths: list[str] = Field(default_factory=list, max_length=100)
    plan_id: UUID | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=100)
