"""Run-owned PG reader for SDK authority; leases use Run execution_epoch."""
import sqlalchemy as sa
from muad_platform_sdk.egress_identity_registry import IdentityUnavailable
from muad_platform_sdk.egress_source_authority import SourceClaim, SourceLease
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..infrastructure.models.async_tools import ToolOperation
from ..infrastructure.models.runtime import RunRecord


async def read_run_source_lease(session: AsyncSession, claim: SourceClaim) -> SourceLease:
    if claim.source_kind != "RUN":
        raise IdentityUnavailable("invalid Run source")
    run = await session.scalar(sa.select(RunRecord).options(load_only(
        RunRecord.tenant_id, RunRecord.id, RunRecord.lease_owner, RunRecord.execution_epoch,
        RunRecord.status, RunRecord.lease_until, RunRecord.deadline_at,
        RunRecord.cancel_requested, RunRecord.is_deleted,
    )).where(RunRecord.tenant_id == claim.tenant_id,
             RunRecord.id == claim.source_id).with_for_update().execution_options(populate_existing=True))
    if run is None:
        raise IdentityUnavailable("Run source unavailable")
    if str(run.status) == "WAITING_TOOL" and not run.is_deleted:
        operation = await session.scalar(
            sa.select(ToolOperation)
            .where(
                ToolOperation.tenant_id == claim.tenant_id,
                ToolOperation.run_id == run.id,
                ToolOperation.operation_kind == "LOCAL_SKILL",
                ToolOperation.status == "RUNNING",
                ToolOperation.owner_type == "RUN",
                ToolOperation.execution_owner == claim.owner,
                ToolOperation.submission_json["source_run_epoch"].astext == str(claim.epoch),
                ToolOperation.is_deleted.is_(False),
                ToolOperation.cancel_requested.is_(False),
                ToolOperation.execution_lease_until.is_not(None),
            )
            .order_by(ToolOperation.execution_lease_until.desc(), ToolOperation.id)
            .limit(1)
            .with_for_update()
        )
        if operation is not None:
            return SourceLease(
                tenant_id=run.tenant_id,
                source_kind="RUN",
                source_id=run.id,
                owner=claim.owner,
                epoch=claim.epoch,
                status="RUNNING",
                expires_at=operation.execution_lease_until,
                deadline_at=run.deadline_at,
                cancel_requested=run.cancel_requested or operation.cancel_requested,
                is_deleted=run.is_deleted,
            )
    return SourceLease(
        tenant_id=run.tenant_id, source_kind="RUN", source_id=run.id, owner=run.lease_owner,
        epoch=run.execution_epoch, status=str(run.status), expires_at=run.lease_until,
        deadline_at=run.deadline_at, cancel_requested=run.cancel_requested, is_deleted=run.is_deleted,
    )
