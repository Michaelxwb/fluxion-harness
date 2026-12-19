"""空回复不得落成"成功但没有正文"：终态前的不变量核验。"""

import json
from uuid import uuid4

import pytest
from muad_agent_core.agent import RunnerEmptyReply
from muad_agent_core.tools import ToolCompleted, not_applicable_outcome
from muad_agent_runtime.application import run_service
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.draft_authorization import DraftActionResolution
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorEvent,
    ExecutorRequest,
)
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_events import DeltaWindow
from muad_agent_runtime.application.run_submission import (
    ENDPOINT_CREATE_RUN,
    RunSubmissionService,
)
from muad_agent_runtime.application.task_tools import CONFIRM_SCHEDULE_DRAFT_TOOL
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, RunRecord
from muad_api.activity_messages import activity_messages
from muad_contracts import ResolvedAgent, ResolvedModel, RunStatus
from sqlalchemy import select

from tests.async_tool_continuations import running_source


async def _stream_empty_outcome(
    async_tool_database, monkeypatch, fake_resolve, *, receipt_text: str = "", blocked: bool = False
):
    factory, context, _, run, identity = await running_source(async_tool_database)
    monkeypatch.setattr(run_service, "get_session_factory", lambda: factory)
    if blocked:
        async def resolve_blocked(*args, **kwargs):
            return DraftActionResolution(preview_blocked=True)

        monkeypatch.setattr(run_service, "resolve_draft_action", resolve_blocked)

    class EmptyReplyExecutor:
        """绕开 Runner 直接给出 COMPLETED + 空正文：模拟 resume 等旁路。"""

        async def run(self):
            yield ExecutorEvent(
                type="runner.outcome",
                data={
                    "status": "COMPLETED",
                    "final_text": "",
                    "receipt_text": receipt_text,
                },
            )

    async def executor_factory(request):
        assert not blocked, "a refused Draft confirmation must not reach the model"
        return EmptyReplyExecutor()

    supervisor = ExecutionSupervisor()
    async with factory() as session:
        run = await session.get(RunRecord, run.id)
        submission = await RunSubmissionService(lambda: factory).record_in(
            session,
            tenant_id=run.tenant_id,
            idempotency_key=str(uuid4()),
            endpoint=ENDPOINT_CREATE_RUN,
            actor_user_id=run.user_id,
            run_id=run.id,
            conversation_id=run.conversation_id,
            request_fingerprint="sha256:" + "d" * 64,
        )
        await session.commit()
        service = run_service.RunService(
            session,
            fake_resolve,
            identity.owner,
            NullPlatformSettingsClient(),
            supervisor=supervisor,
            executor_factory=executor_factory,
            context_builder=DbBackedContextBuilder(session_factory=lambda: factory),
        )
        events = [
            event
            async for event in service._stream_run(
                run=run,
                agent=context.agent,
                model=context.model,
                skills=(),
                mcp_servers=(),
                mcp_secrets={},
                history=(),
                submission_id=submission.id,
                resumed=True,
            )
        ]
    await supervisor.close()
    return factory, run, events


async def test_blocked_draft_uses_a_durable_reply_without_building_an_executor(
    async_tool_database, monkeypatch, fake_resolve
) -> None:
    _, _, events = await _stream_empty_outcome(
        async_tool_database, monkeypatch, fake_resolve, blocked=True
    )
    assert events[-1].type == "run.completed"
    assert events[-1].data["final_text"] == activity_messages("zh-CN").fixed(
        "schedule_draft_preview_blocked"
    )


async def _never_cancelled() -> bool:
    return False


def _executor_request() -> ExecutorRequest:
    return ExecutorRequest(
        agent=ResolvedAgent(
            id=uuid4(), key="agent", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid4(), revision=1, model_id="probe", base_url="http://model.invalid", params={}
        ),
        input_text="确认",
        is_cancel_requested=_never_cancelled,
    )


class _ReceiptThenEmptyRunner:
    """工具回执成功落库后，模型最后一轮返回空正文。"""

    def __init__(self, receipt: str | None, *, externalized: bool = False) -> None:
        self._receipt = receipt
        self._externalized = externalized

    async def run(self, request, **callbacks):
        if self._receipt is not None:
            raw = json.dumps({"status": "CONFIRMED", "message": self._receipt}, ensure_ascii=False)
            content = (
                json.dumps(
                    {"artifact": {"artifact_id": str(uuid4()), "size": len(raw), "preview": raw}},
                    ensure_ascii=False,
                )
                if self._externalized
                else raw
            )
            await callbacks["on_tool_completed"](
                ToolCompleted(
                    tool_call_id="call-confirm",
                    tool_name=CONFIRM_SCHEDULE_DRAFT_TOOL,
                    status="OK",
                    outcome=not_applicable_outcome(),
                    content=content,
                )
            )
        raise RunnerEmptyReply("model returned an empty reply")


async def test_empty_reply_after_a_confirmation_receipt_completes_with_the_receipt() -> None:
    receipt = "已确认，定时任务已生效。"
    executor = AgentRunnerExecutor(
        runner=_ReceiptThenEmptyRunner(receipt),
        request=_executor_request(),
        delta_window=DeltaWindow(flush_interval_sec=1.0, flush_bytes=1024),
    )

    events = [event async for event in executor.run()]

    assert [event.type for event in events] == ["tool.completed", "runner.outcome"]
    assert events[-1].data["status"] == "COMPLETED"
    assert events[-1].data["final_text"] == receipt
    assert events[-1].data["receipt_text"] == receipt


async def test_empty_reply_after_externalized_confirmation_receipt_completes_with_the_receipt() -> None:
    receipt = "已拒绝该定时任务预览，未创建或修改定时任务。"
    executor = AgentRunnerExecutor(
        runner=_ReceiptThenEmptyRunner(receipt, externalized=True),
        request=_executor_request(),
        delta_window=DeltaWindow(flush_interval_sec=1.0, flush_bytes=1024),
    )

    events = [event async for event in executor.run()]

    assert events[-1].data["status"] == "COMPLETED"
    assert events[-1].data["final_text"] == receipt
    assert events[-1].data["receipt_text"] == receipt


async def test_empty_reply_without_a_receipt_still_fails() -> None:
    executor = AgentRunnerExecutor(
        runner=_ReceiptThenEmptyRunner(None),
        request=_executor_request(),
        delta_window=DeltaWindow(flush_interval_sec=1.0, flush_bytes=1024),
    )

    with pytest.raises(RunnerEmptyReply):
        [event async for event in executor.run()]


async def test_completed_run_without_visible_text_fails_with_platform_finalization(
    async_tool_database, monkeypatch, fake_resolve
):
    factory, run, events = await _stream_empty_outcome(
        async_tool_database, monkeypatch, fake_resolve
    )

    assert events[-1].type == "run.failed"
    assert events[-1].data["error_code"] == "MODEL_EMPTY_REPLY"
    assert events[-1].data["finalization"]["termination"]["reason"] == "RUN_ERROR"
    assert events[-1].data["final_text"]
    async with factory() as session:
        saved = await session.get(RunRecord, run.id)
        assert saved.status == RunStatus.FAILED and saved.error_code == "MODEL_EMPTY_REPLY"
        message = await session.scalar(
            select(CanonicalEvent).where(
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
            )
        )
        assert message is not None, "失败也要有平台直出的可见结论"
        assert message.payload_json["text"] == events[-1].data["final_text"]


async def test_completed_run_without_text_uses_the_schedule_confirm_receipt(
    async_tool_database, monkeypatch, fake_resolve
):
    """确认/拒绝工具已给出用户可见回执时，模型没写正文也不算失败：回执就是正文。"""
    receipt = "已确认，定时任务已生效。"
    factory, run, events = await _stream_empty_outcome(
        async_tool_database, monkeypatch, fake_resolve, receipt_text=receipt
    )

    assert events[-1].type == "run.completed"
    async with factory() as session:
        saved = await session.get(RunRecord, run.id)
        assert saved.status == RunStatus.COMPLETED
        message = await session.scalar(
            select(CanonicalEvent).where(
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
            )
        )
        assert message is not None
        assert message.payload_json["text"] == receipt
