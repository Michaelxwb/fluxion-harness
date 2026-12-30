from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from muad_contracts import CancelSource, ChannelContext, RunStatus, WaitReason
from muad_contracts.im import StopCommand
from pydantic import BaseModel, ConfigDict, Field

from ..infrastructure.models.runtime import Conversation, RunRecord, RuntimeSnapshot
from .channel_conversations import CONVERSATION_ACTIVE
from .execution_status import project_execution_status


@dataclass(frozen=True, slots=True)
class RunWaitSummary:
    """API-05：Run 详情的只读等待投影（等待起点/原因 + 异步操作计数）。"""

    waiting_since: datetime | None
    waiting_reason: WaitReason | None
    pending_join_count: int
    pending_submission_count: int
    continuation_count: int


class CancelActiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    platform_user_id: uuid.UUID
    #: 来源身份：只取消**该来源**的活跃 Run（不猜「用户+Agent 最新 Run」）。
    source: CancelSource
    command: StopCommand


class CreateConversationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    platform_user_id: uuid.UUID
    #: 入站渠道身份：入口 UUID 决定会话归属与当前指针，外线线程由同一份身份派生。
    channel: ChannelContext
    #: 上游（BFF）本地会话 id：用于崩溃孤儿会话的查询/清理；不改变会话核属维度。
    client_ref: str | None = Field(default=None, min_length=1, max_length=256)


def display_run_status(status: str, cancel_requested: bool) -> str:
    if cancel_requested and status in (RunStatus.CREATED, RunStatus.RUNNING):
        return "CANCELLING"
    return status


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def conversation_created_view(conversation: Conversation) -> dict[str, Any]:
    """只投影创建时的事实。同键重放时会话可能已有消息，初始两个时间均来自插入事务的 now()。"""
    created_at = _isoformat(conversation.create_time)
    return {
        "conversation_id": str(conversation.id),
        "agent_id": str(conversation.agent_id),
        "user_id": str(conversation.user_id),
        # 入口归属是会话的公开事实（API-08 201 的 `entry_id` 投影）：不可归属入口为 None。
        "entry_id": (
            str(conversation.channel_account_id)
            if conversation.channel_account_id is not None
            else None
        ),
        "title": None,
        "status": CONVERSATION_ACTIVE,
        "last_seq": 0,
        "last_run_id": None,
        "create_time": created_at,
        "update_time": created_at,
    }


def snapshot_summary(snapshot: RuntimeSnapshot | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    catalog_revision, catalog_hash = _mcp_catalog_summary(snapshot.mcp_catalog_json)
    return {
        "snapshot_id": str(snapshot.id),
        "schema_version": snapshot.schema_version,
        "agent_revision": snapshot.agent_revision,
        "model_revision": snapshot.model_revision,
        "prompt_template_version": snapshot.prompt_template_version,
        "content_hash": snapshot.content_hash,
        "mcp_catalog_revision": catalog_revision,
        "mcp_catalog_hash": catalog_hash,
    }


def _mcp_catalog_summary(catalog: list[dict[str, Any]] | None) -> tuple[int | None, str | None]:
    if not catalog:
        return None, None
    first = catalog[0]
    revision = first.get("catalog_revision")
    catalog_hash = first.get("catalog_hash")
    return (
        revision if isinstance(revision, int) else None,
        catalog_hash if isinstance(catalog_hash, str) else None,
    )


def run_view(run: RunRecord, snapshot: RuntimeSnapshot | None, wait: RunWaitSummary) -> dict[str, Any]:
    return {
        "run_id": str(run.id),
        "conversation_id": str(run.conversation_id),
        "agent_id": str(run.agent_id),
        "user_id": str(run.user_id),
        "status": display_run_status(run.status, run.cancel_requested),
        # 持久阶段投影（TASK-036 的唯一投影函数）：网页 202/恢复回执与 SSE/详情同源，不推算。
        "execution_status": project_execution_status(run).model_dump(mode="json"),
        "trace_id": run.trace_id,
        "cancel_requested": run.cancel_requested,
        "error_code": run.error_code,
        "error_message": run.error_message,
        "start_time": _isoformat(run.start_time),
        "end_time": _isoformat(run.end_time),
        "deadline_at": _isoformat(run.deadline_at),
        "waiting_since": _isoformat(wait.waiting_since),
        "waiting_reason": wait.waiting_reason.value if wait.waiting_reason is not None else None,
        "pending_join_count": wait.pending_join_count,
        "pending_submission_count": wait.pending_submission_count,
        "continuation_count": wait.continuation_count,
        "snapshot": snapshot_summary(snapshot),
    }


def run_cancel_view(
    run: RunRecord, *, include_cancel_requested: bool = False
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "run_id": str(run.id),
        "status": display_run_status(run.status, run.cancel_requested),
    }
    if include_cancel_requested:
        view["cancel_requested"] = run.cancel_requested
    return view
