"""Validate stored Skill versions at activation and during the release inventory."""

import asyncio
from dataclasses import dataclass
from uuid import UUID

from muad_api import AppError
from muad_contracts.skill_invocation import SkillInvocationContract
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.control import Skill, SkillArtifact
from ..infrastructure.skill_artifact_store import artifact_path
from ..infrastructure.skill_validator import (
    VALIDATION_INVALID,
    VALIDATION_READY,
    ZIP_BYTES_LIMIT,
    checksum_of,
    invalid_package,
    validated_package,
)

CONTRACT_INVALID = "INVOCATION_CONTRACT_INVALID"


def require_ready_artifact(artifact: SkillArtifact) -> None:
    if artifact.validation_status != VALIDATION_READY:
        raise invalid_package(CONTRACT_INVALID, detail=artifact.validation_message)


def _verify_stored_contract(artifact: SkillArtifact) -> None:
    contract = artifact.frontmatter_json.get("invocation_contract")
    if contract is not None:
        try:
            SkillInvocationContract.model_validate(contract)
        except ValidationError as exc:
            raise invalid_package(CONTRACT_INVALID) from exc
        return

    # A version without a stored contract may be instruction-only. The archive is
    # authoritative about executable files and explicitly declared entrypoints.
    with artifact_path(artifact.storage_key).open("rb") as archive:
        content = archive.read(ZIP_BYTES_LIMIT + 1)
    if len(content) > ZIP_BYTES_LIMIT or checksum_of(content) != artifact.checksum:
        raise invalid_package(CONTRACT_INVALID)
    with validated_package(content) as package:
        if package.manifest.invocation_contract is not None or artifact.default_script:
            raise invalid_package(CONTRACT_INVALID)


async def require_activation_contract(artifact: SkillArtifact) -> None:
    require_ready_artifact(artifact)
    try:
        await asyncio.to_thread(_verify_stored_contract, artifact)
    except OSError as exc:
        raise invalid_package(CONTRACT_INVALID, detail="Skill archive could not be read") from exc


@dataclass(frozen=True, slots=True)
class InvalidSkillVersion:
    skill_key: str
    artifact_id: UUID
    version: str


async def revalidate_skill_versions(
    session: AsyncSession, tenant_id: str
) -> list[InvalidSkillVersion]:
    """Record eligibility for current and pending versions once, off the execution path."""
    statement = (
        select(Skill.key, SkillArtifact)
        .join(SkillArtifact, SkillArtifact.skill_id == Skill.id)
        .where(
            Skill.tenant_id == tenant_id,
            Skill.is_deleted.is_(False),
            SkillArtifact.is_deleted.is_(False),
            or_(
                SkillArtifact.id == Skill.current_artifact_id,
                SkillArtifact.review_status == "PENDING",
            ),
        )
        .execution_options(yield_per=100)
    )
    invalid: list[InvalidSkillVersion] = []
    async for skill_key, artifact in await session.stream(statement):
        if artifact.validation_status == VALIDATION_READY:
            try:
                await asyncio.to_thread(_verify_stored_contract, artifact)
            except (AppError, OSError):
                # 与生效路径同一口径：归档不可读也算不可通过，不能让清单停在这一行。
                artifact.validation_status = VALIDATION_INVALID
                artifact.validation_message = CONTRACT_INVALID
        if artifact.validation_status != VALIDATION_READY:
            invalid.append(InvalidSkillVersion(skill_key, artifact.id, artifact.version))
    return invalid
