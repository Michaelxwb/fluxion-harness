"""Match a delivery to its frozen recipient and immutable attachment before a replay."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from muad_api import AppError
from muad_contracts import DeliveryResponse, DeliveryRouteInput, delivery_target_key
from muad_message_delivery import execution_final_key, judge_response, run_artifact_key
from pydantic import HttpUrl
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import LateralFromClause

from ...infrastructure.models.runtime import Artifact, MessageDelivery, RunRecord
from ..delivery_lease import DeliveryReceipt
from ..message_delivery_pump import MessageSendOutcome
from .reference import attachment_ref
from .task_artifacts import task_delivery_parent

UNSETTLED = ("PENDING", "DELIVERING", "UNKNOWN")

_TASK_OUTBOX = sa.table(
    "message_outbox",
    sa.column("tenant_id", sa.String()),
    sa.column("task_id", sa.Uuid()),
    sa.column("kind", sa.String()),
    sa.column("target_key", sa.String()),
    sa.column("route_json", JSONB()),
    sa.column("payload_json", JSONB()),
    sa.column("status", sa.String()),
    sa.column("is_deleted", sa.Boolean()),
    schema="task",
)


@dataclass(frozen=True, slots=True)
class PriorDelivery:
    # Worker 已冻结此版本但 Runtime 尚未登记时，只有发送意图，没有可采信的回执。
    message: MessageDelivery | None
    verified_parent_id: UUID | None
    source_run_id: UUID | None


def _artifact_reference() -> sa.ColumnElement[object]:
    return sa.func.jsonb_build_array(sa.func.jsonb_build_object("artifact_id", Artifact.id))


def _awaiting_handoff(
    parent: LateralFromClause, route: DeliveryRouteInput, target_key: str,
) -> sa.ColumnElement[bool]:
    """只读任务发件箱。每个不可变版本有独立的 artifact_id，不能用同名或同内容替代。"""
    out = _TASK_OUTBOX.c
    return sa.select(1).select_from(_TASK_OUTBOX).where(
        out.tenant_id == Artifact.tenant_id, out.is_deleted.is_(False),
        sa.or_(out.task_id == Artifact.task_id, out.task_id == parent.c.verified_parent_id),
        out.kind == "TASK_RESULT", out.status.in_(("PREPARING", "PENDING", "UNKNOWN")),
        out.target_key == target_key, out.route_json == route.model_dump(mode="json"),
        out.payload_json["attachments"].contains(_artifact_reference()),
    ).correlate(Artifact, parent).exists()


def _prior_receipt(
    parent: LateralFromClause, *, tenant_id: str, run_id: UUID,
    conversation_id: UUID | None, target_key: str,
) -> LateralFromClause:
    msg = MessageDelivery
    target = msg.target_key == target_key
    unsettled = msg.status.in_(UNSETTLED)
    owners = sa.select(RunRecord.id).where(
        RunRecord.tenant_id == tenant_id, RunRecord.conversation_id == conversation_id,
    )
    same_file = msg.payload_json["attachments"].contains(_artifact_reference())
    same_bytes = msg.payload_json["attachments"].contains(
        sa.func.jsonb_build_array(sa.func.jsonb_build_object("checksum", Artifact.checksum))
    )
    related = sa.or_(
        sa.and_(
            msg.owner_type == "TASK", target, same_file,
            sa.or_(msg.owner_id == Artifact.task_id, msg.owner_id == parent.c.parent_id),
        ),
        sa.and_(
            msg.owner_type == "RUN", msg.kind == "ARTIFACT",
            sa.or_(msg.owner_id == run_id, msg.owner_id == Artifact.run_id, msg.owner_id.in_(owners)),
            sa.or_(target, msg.owner_id == run_id, unsettled),
            sa.or_(same_file, sa.and_(unsettled, same_bytes)),
        ),
    )
    return (
        sa.select(msg)
        .where(msg.tenant_id == tenant_id, msg.is_deleted.is_(False), related,
               sa.or_(
                   msg.status.in_((*UNSETTLED, "DELIVERED", "DEGRADED")),
                   sa.and_(msg.owner_type == "TASK", msg.status == "FAILED",
                           msg.delivery_result["result"]["parts"][0].is_not(None)),
               ))
        .order_by(unsettled.desc(), (msg.owner_id == run_id).desc(), msg.create_time.desc(), msg.id)
        .limit(1).correlate(Artifact, parent).lateral()
    )


def with_prior_delivery(
    scoped: sa.Select[tuple[Artifact]], *, tenant_id: str, run_id: UUID,
    conversation_id: UUID | None, route: DeliveryRouteInput,
) -> sa.Select[tuple[Artifact, MessageDelivery | None, UUID | None, UUID | None, bool]]:
    """Read one snapshot. An actual receipt takes precedence over lagging Worker confirmation."""
    parent = task_delivery_parent(tenant_id)
    target_key = delivery_target_key(route)
    previous = _prior_receipt(
        parent, tenant_id=tenant_id, run_id=run_id, conversation_id=conversation_id,
        target_key=target_key,
    )
    prior = aliased(MessageDelivery, previous)
    awaiting = sa.case(
        (sa.and_(Artifact.task_id.is_not(None), prior.id.is_(None)),
         _awaiting_handoff(parent, route, target_key)),
        else_=False,
    )
    return (
        scoped.add_columns(prior, parent.c.verified_parent_id, parent.c.source_run_id, awaiting)
        .outerjoin_from(Artifact, parent, sa.true()).outerjoin_from(Artifact, prior, sa.true())
    )


def delivery_ordinal(
    previous: MessageDelivery, verified_parent_id: UUID | None, row: Artifact, route: DeliveryRouteInput,
    user_id: UUID | None, agent_id: UUID | None,
) -> int | None:
    if (previous.tenant_id != row.tenant_id or previous.route_json != route.model_dump(mode="json")
            or previous.target_key != delivery_target_key(route)
            or previous.platform_user_id != user_id or previous.agent_id != agent_id):
        return None
    attachments = previous.payload_json.get("attachments")
    ref = attachment_ref(row).model_dump(mode="json")
    if previous.owner_type == "TASK":
        if (row.task_id is None or previous.owner_id not in (row.task_id, verified_parent_id)
                or previous.kind != "TASK_RESULT"
                or previous.message_key != execution_final_key(previous.owner_id)
                or not isinstance(attachments, list) or ref not in attachments
                or not all(isinstance(item, dict) for item in attachments)
                or sum(item.get("artifact_id") == str(row.id) for item in attachments) != 1):
            return None
        return attachments.index(ref) + 1
    if (previous.owner_type == "RUN" and previous.kind == "ARTIFACT"
            and previous.message_key == run_artifact_key(previous.owner_id, row.id) and attachments == [ref]):
        return 1
    return None


def stored_task_outcome(message: MessageDelivery, row: Artifact, ordinal: int) -> MessageSendOutcome:
    """Read the original acknowledgement only when it belongs to the current attempt."""
    unknown = MessageSendOutcome("UNKNOWN")
    if message.status not in {"DELIVERED", "DEGRADED", "FAILED"}:
        return unknown
    if message.status != "FAILED" and message.delivered_at is None:
        return unknown
    if message.delivery_result is None:
        if (message.owner_id == row.task_id and message.status == "DELIVERED"
                and len(message.payload_json["attachments"]) == 1):
            return MessageSendOutcome("DELIVERED")
        return unknown
    try:
        receipt = DeliveryReceipt.from_json(message.delivery_result)
    except AppError:
        return unknown
    if (receipt.outcome != message.status or receipt.attempt != message.attempt_count
            or receipt.lease_epoch != message.lease_epoch or receipt.result is None):
        return unknown
    return task_part_outcome(message, ordinal, MessageSendOutcome(receipt.outcome, receipt.result))


def task_part_outcome(
    message: MessageDelivery, ordinal: int, outcome: MessageSendOutcome,
) -> MessageSendOutcome:
    """Check frozen ordinals before using a file result. A degraded body says nothing about the file."""
    unknown = MessageSendOutcome("UNKNOWN")
    text = message.payload_json.get("text", "")
    if (outcome.outcome not in {"DELIVERED", "DEGRADED", "FAILED"}
            or outcome.result is None or not isinstance(text, str)):
        return unknown
    success = outcome.outcome != "FAILED"
    try:
        response = DeliveryResponse.model_validate({
            "accepted": success, "delivered": success, "deduplicated": True, "outcome": outcome.outcome,
            "parts": outcome.result.get("parts"), "fallback_url": outcome.result.get("fallback_url"),
        }, strict=True)
        judged = judge_response(
            response, expected_attachments=len(message.payload_json["attachments"]),
            expected_text=bool(text.strip()), require_complete=True,
        )
        if judged.outcome != outcome.outcome:
            return unknown
        parts = [part for part in judged.parts if part.kind == "ATTACHMENT"]
        selected = parts[ordinal - 1]
        if selected.status == "DEGRADED":
            link = response.fallback_url
            if not link or sum(part.status == "DEGRADED" for part in parts) != 1:
                return unknown
            HttpUrl(link)
            return MessageSendOutcome("DEGRADED", {"fallback_url": link})
        return MessageSendOutcome(selected.status, {"code": selected.reason_code})
    except ValueError:
        return unknown
