"""API-10：Human 回答（design §3.4.2 / §3.4.6 / §3.5.8）。

回答是**按 interaction_id 的显式动作**：问题不属于任何 Conversation，服务端不按文本猜。
两侧 CAS（interaction OPEN + execution WAITING_HUMAN）与幂等都在
`application/human_interactions.py`；本路由只做身份/幂等台账/封套。

台账 `human-respond` 与 interaction 级幂等互补：`Idempotency-Key` 管"同一次提交重放"，
回答内容指纹管"同一问题被不同请求以不同答案二次回答"（后者必须冲突，不能静默覆盖）。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from muad_api import ApiResponse, AppError, ok
from muad_api.error_codes import ErrorCode
from muad_api.security import require_internal_service
from muad_contracts import HumanInteractionStatus, HumanRespondRequest, HumanRespondResponse, TaskStatus
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.human_interactions import HumanAnswerTarget, HumanInteractionService
from ..application.submissions import (
    IDEMPOTENCY_HEADER,
    SubmissionEndpoint,
    TaskSubmissionService,
    resolve_idempotency_key,
    submission_fingerprint,
)
from ..infrastructure.db import get_session
from ..infrastructure.db_clock import database_now
from ..infrastructure.wakeup_hint import Wakeup
from .deps import (
    AgentId,
    AgentIds,
    RequiredActorUserId,
    commit_and_wake,
    ensure_tenant_consistent,
    get_tenant_id,
    narrow_agent_ids,
)

router = APIRouter(
    prefix="/internal/human-interactions",
    tags=["human-interactions"],
    dependencies=[Depends(require_internal_service)],
)

TenantId = Annotated[str, Depends(get_tenant_id)]
Session = Annotated[AsyncSession, Depends(get_session)]


def respond_fingerprint_action(body: HumanRespondRequest) -> dict[str, Any]:
    """幂等指纹只纳入实际提供的业务字段；默认 None 不改变旧请求的指纹。"""
    action: dict[str, Any] = {"response": body.response}
    if body.expected_task_id is not None:
        action["expected_task_id"] = str(body.expected_task_id)
    return action


@router.post("/{interaction_id}/respond")
async def respond(
    interaction_id: uuid.UUID,
    body: HumanRespondRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    actor_user_id: RequiredActorUserId,
    agent_id: AgentId,
    agent_ids: AgentIds,
) -> ApiResponse[Any]:
    ensure_tenant_consistent(request, tenant_id)
    allowed = narrow_agent_ids(agent_ids, agent_id)
    if not allowed:
        raise AppError(ErrorCode.TASK_ACCESS_DENIED)
    target = HumanAnswerTarget(interaction_id, tenant_id, actor_user_id, allowed, body.expected_task_id)
    key = resolve_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER), None)
    endpoint = SubmissionEndpoint.HUMAN_RESPOND
    fingerprint = submission_fingerprint(
        endpoint=endpoint, tenant_id=tenant_id, actor_user_id=actor_user_id,
        target_id=interaction_id, action=respond_fingerprint_action(body),
    )
    submissions = TaskSubmissionService(session)
    first = await submissions.admit(
        tenant_id=tenant_id, idempotency_key=key, endpoint=endpoint, fingerprint=fingerprint,
    )
    if first is not None:
        interaction = await target.load(session)
        if interaction.execution_id != first.task_id:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return ok(request.app.state.message_catalog, first.response_json)
    service = HumanInteractionService(session, now=await database_now(session))
    closed_id, execution_id, requeued = await service.respond(target, response=body.response)
    payload = HumanRespondResponse(
        interaction_id=closed_id, status=HumanInteractionStatus.RESOLVED,
        execution_id=execution_id, execution_status=TaskStatus.QUEUED,
    ).model_dump(mode="json")
    await submissions.record_in(
        tenant_id=tenant_id, idempotency_key=key, endpoint=endpoint, actor_user_id=actor_user_id,
        request_fingerprint=fingerprint, response=payload, task_id=execution_id,
    )
    await commit_and_wake(session, request, Wakeup.CLAIM if requeued else None)
    return ok(request.app.state.message_catalog, payload)


__all__ = ["router"]
