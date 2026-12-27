"""Match a delivery to its frozen recipient and immutable attachment before a replay."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from muad_contracts import DeliveryRouteInput, delivery_target_key
from muad_message_delivery import execution_final_key, run_artifact_key
from sqlalchemy.orm import aliased

from ...infrastructure.models.runtime import Artifact, MessageDelivery, RunRecord
from .reference import attachment_ref

UNSETTLED = ("PENDING", "DELIVERING", "UNKNOWN")


def with_prior_delivery(
    scoped: sa.Select[tuple[Artifact]], *, tenant_id: str, run_id: UUID,
    conversation_id: UUID | None, route: DeliveryRouteInput,
) -> sa.Select[tuple[Artifact, MessageDelivery]]:
    """Look up at most one receipt alongside the authorized artifact. Uncertainty wins."""
    msg = MessageDelivery
    target = msg.target_key == delivery_target_key(route)
    unsettled = msg.status.in_(UNSETTLED)
    owners = sa.select(RunRecord.id).where(
        RunRecord.tenant_id == tenant_id, RunRecord.conversation_id == conversation_id,
    )
    same_file = msg.payload_json["attachments"].contains(
        sa.func.jsonb_build_array(sa.func.jsonb_build_object("artifact_id", Artifact.id))
    )
    same_bytes = msg.payload_json["attachments"].contains(
        sa.func.jsonb_build_array(sa.func.jsonb_build_object("checksum", Artifact.checksum))
    )
    related = sa.or_(
        sa.and_(msg.owner_type == "TASK", msg.owner_id == Artifact.task_id, target, same_file),
        sa.and_(
            msg.owner_type == "RUN", msg.kind == "ARTIFACT",
            sa.or_(msg.owner_id == run_id, msg.owner_id == Artifact.run_id, msg.owner_id.in_(owners)),
            sa.or_(target, msg.owner_id == run_id, unsettled),
            sa.or_(same_file, sa.and_(unsettled, same_bytes)),
        ),
    )
    previous = (
        sa.select(msg)
        .where(msg.tenant_id == tenant_id, msg.is_deleted.is_(False), related,
               msg.status.in_((*UNSETTLED, "DELIVERED", "DEGRADED")))
        .order_by(unsettled.desc(), (msg.owner_id == run_id).desc(), msg.create_time.desc(), msg.id)
        .limit(1).correlate(Artifact).lateral()
    )
    prior = aliased(MessageDelivery, previous)
    return scoped.add_columns(prior).outerjoin(prior, sa.true())


def matches_delivery(
    previous: MessageDelivery, row: Artifact, route: DeliveryRouteInput,
    user_id: UUID | None, agent_id: UUID | None,
) -> bool:
    if (previous.route_json != route.model_dump(mode="json")
            or previous.target_key != delivery_target_key(route)
            or previous.platform_user_id != user_id or previous.agent_id != agent_id):
        return False
    attachments = previous.payload_json.get("attachments")
    ref = attachment_ref(row).model_dump(mode="json")
    if previous.owner_type == "TASK":
        return (
            row.task_id == previous.owner_id and previous.kind == "TASK_RESULT"
            and previous.message_key == execution_final_key(previous.owner_id)
            and isinstance(attachments, list) and attachments.count(ref) == 1
        )
    return previous.message_key == run_artifact_key(previous.owner_id, row.id) and attachments == [ref]
