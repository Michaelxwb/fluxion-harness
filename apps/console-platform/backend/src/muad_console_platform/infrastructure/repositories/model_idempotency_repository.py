"""凭据和额度组的创建回执。事务由调用方持有，重放只返回资源 ID。"""

import hashlib
import uuid
from dataclasses import dataclass

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.control import SkillImportIdempotency


@dataclass(frozen=True, slots=True)
class ModelCreateReceipt:
    tenant_id: str
    endpoint: str
    key: str
    fingerprint: str

    async def lock_and_read(self, session: AsyncSession) -> uuid.UUID | None:
        digest = hashlib.sha256(f"{self.tenant_id}|{self.key}|{self.endpoint}".encode()).digest()
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        await session.execute(select(func.pg_advisory_xact_lock(lock_key)))
        record = await session.scalar(
            select(SkillImportIdempotency).where(
                SkillImportIdempotency.tenant_id == self.tenant_id,
                SkillImportIdempotency.idempotency_key == self.key,
                SkillImportIdempotency.endpoint == self.endpoint,
                SkillImportIdempotency.is_deleted.is_(False),
            )
        )
        if record is None:
            return None
        if record.request_fingerprint != self.fingerprint:
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return uuid.UUID(str(dict(record.response_json)["id"]))

    async def record(self, session: AsyncSession, resource_id: uuid.UUID) -> None:
        session.add(
            SkillImportIdempotency(
                tenant_id=self.tenant_id,
                idempotency_key=self.key,
                endpoint=self.endpoint,
                request_fingerprint=self.fingerprint,
                response_json={"id": str(resource_id)},
            )
        )
        await session.flush()
