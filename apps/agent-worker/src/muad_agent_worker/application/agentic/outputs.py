"""Task-owned 产物的模型可见事实（供 Agentic 工具回投）。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class RegisteredSkillOutput:
    artifact_id: UUID
    relative_path: str
    filename: str
    media_type: str
    size: int
    checksum: str
    version: int = 1

    def as_payload(self) -> dict[str, object]:
        return {
            "artifact_id": str(self.artifact_id),
            "relative_path": self.relative_path,
            "filename": self.filename,
            "media_type": self.media_type,
            "size": self.size,
            "checksum": self.checksum,
            "version": self.version,
        }


__all__ = ["RegisteredSkillOutput"]
