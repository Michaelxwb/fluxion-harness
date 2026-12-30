import asyncio
import dataclasses
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from muad_agent_core.agent import AgentRunner
from muad_agent_core.hooks import HookPipeline
from muad_agent_core.model import (
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUnavailableError,
)
from muad_agent_core.prompt import (
    CATALOG_TRUNCATED_NOTE,
    MAX_CATALOG_ENTRIES,
    DefaultPromptBuilder,
    PromptSkill,
    builder,
    prompt_skill,
    render_skill_entry,
)
from muad_agent_core.tools import ToolConcurrency, ToolRegistry
from muad_agent_runtime.api.deps import get_executor_factory
from muad_agent_runtime.application.async_tools.control_dispatcher import ControlDispatcher
from muad_agent_runtime.application.async_tools.operations import DurableTaskSubmitter
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorFactory,
    ExecutorRequest,
    RunExecutor,
    build_registry,
    resolve_model_api_key,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import RunRecord
from muad_agent_runtime.main import app
from muad_agent_tools.runtime.questions import ask_user_definition
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import ResolvedAgent, ResolveDefinitionResponse, ResolvedModel, ResolvedSkill
from muad_contracts.platform_settings import NullPlatformSettingsClient, PlatformSettingsClient
from muad_platform_sdk import SecretValue

from agent_runtime.conftest import FakeExecutor, FakeResolveClient, TenantContext, parse_sse
from agent_runtime.test_async_skill_preflight import CONTRACT, _skill
from agent_runtime.test_execution_defaults_settings import _cache
from tests.kernel_adapter_contract import MODEL_PARAM_CASES, ScriptedModelProvider, assert_model_params

#: 稳定入口身份：同一测试的多条消息必须落在同一条会话上（入口是会话作用域的一部分）。
ENTRY_ID = uuid.uuid4()


class StaticProvider:
    def __init__(self, *, content: str = "", error: Exception | None = None) -> None:
        self.requests: list[ModelRequest] = []
        self._content = content
        self._error = error

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if self._error is not None:
            raise self._error
        return ModelResponse(
            content=self._content,
            finish_reason="stop",
            input_tokens=3,
            output_tokens=5,
        )

    async def stream(self, request: ModelRequest, on_delta: Any) -> ModelResponse:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        for chunk in (self._content[: len(self._content) // 2], self._content[len(self._content) // 2 :]):
            if chunk:
                await on_delta(chunk)
        return ModelResponse(
            content=self._content,
            finish_reason="stop",
            input_tokens=3,
            output_tokens=5,
        )


def _factory(provider: ModelProvider, *, retries: int) -> ExecutorFactory:
    async def factory(request: ExecutorRequest) -> RunExecutor:
        agent = request.agent.model_copy(update={"runtime_config": {"max_model_retries": retries}})
        runner = AgentRunner(provider=provider, registry=ToolRegistry(), hooks=HookPipeline())
        return AgentRunnerExecutor(runner=runner, request=dataclasses.replace(request, agent=agent))

    return factory


@pytest.fixture
def executor_factory() -> ExecutorFactory:
    return _factory(StaticProvider(content="hello from model"), retries=1)


def _headers(tenant: TenantContext) -> dict[str, str]:
    return {"X-Tenant-Id": tenant.tenant_id}


def _payload(tenant: TenantContext) -> dict[str, Any]:
    return {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {"type": "WECOM", "entry_id": str(ENTRY_ID), "bot_id": "bot-1"},
        "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": "run it"},
    }


async def test_runner_executor_streams_final_text(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    assert response.status_code == 200

    events = parse_sse(response.text)
    deltas = [event for event in events if event["type"] == "message.delta"]
    assert "".join(str(event["data"]["delta"]) for event in deltas) == "hello from model"
    assert events[-1]["type"] == "run.completed"
    assert events[-1]["data"]["final_text"] == "hello from model"
    assert events[-1]["data"]["status"] == "COMPLETED"

    run_id = uuid.UUID(events[0]["run_id"])
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        assert run.status == "COMPLETED"


@pytest.mark.parametrize(
    ("instruction", "locale", "language"),
    [("本轮请用英文回答。", "en-US", "English"), ("Please answer in Chinese.", "zh-CN", "Chinese")],
)
async def test_submission_locale_reaches_gateway_before_model_activity(
    client: AsyncClient, tenant: TenantContext, instruction: str, locale: str, language: str,
) -> None:
    from muad_im_gateway.application.sse import iter_sse_events

    original = "好的，收到。 /assets/设备.json ok"
    provider = StaticProvider(content=original)
    app.dependency_overrides[get_executor_factory] = lambda: _factory(provider, retries=1)
    payload = _payload(tenant)
    payload["message"]["text"] = instruction
    response = await client.post("/v1/runs", json=payload, headers=_headers(tenant))
    assert response.status_code == 200
    events = [event async for event in iter_sse_events(response.aiter_text(chunk_size=17))]
    kinds = [event.type for event in events]
    assert kinds.count("run.reply_locale") == 1
    index = kinds.index("run.reply_locale")
    assert kinds.index("run.created") < index < kinds.index("model.started")
    assert events[index].data == {"reply_locale": locale}
    assert events[index].run_id == events[0].run_id
    assert len(provider.requests) == 1
    system = str(provider.requests[0].messages[0].content)
    assert system.count("## Reply language") == 1
    assert f"Use {language} ({locale})" in system
    assert "".join(e.data["delta"] for e in events if e.type == "message.delta") == original
    assert events[-1].data["final_text"] == original


class _QuestionProvider(StaticProvider):
    async def stream(self, request: ModelRequest, on_delta: Any) -> ModelResponse:
        from muad_agent_core.model import ModelToolCall

        if self.requests:
            return await super().stream(request, on_delta)
        self.requests.append(request)
        return ModelResponse(
            content="", finish_reason="tool_calls",
            tool_calls=(ModelToolCall(
                id="plan", name="ask_user", arguments={
                    "question": "选择计划",
                    "options": [
                        {"id": "a", "label": "MSSP only"},
                        {"id": "b", "label": "MSSW only"},
                        {"id": "c", "label": "Build MSSP first, keep MSSW as a placeholder"},
                    ],
                },
            ),),
        )


def _question_executor(
    request: ExecutorRequest, provider: ModelProvider, registry: ToolRegistry,
) -> RunExecutor:
    from muad_agent_runtime.application.executor import flushable_event_port
    from muad_agent_runtime.application.human_question import HumanQuestion

    ctx = request.run_context
    assert ctx and ctx.submission_id and request.execution_identity and request.runtime_events
    question = HumanQuestion(
        get_session_factory(), request.execution_identity, ctx.submission_id, None,
        flush_pending=flushable_event_port(request.runtime_events).flush_pending,
    )
    registry.register(ask_user_definition(question.ask))
    runner = AgentRunner(provider=provider, registry=registry, tool_suspension=question)
    return AgentRunnerExecutor(runner=runner, request=request)


def _question_factory(provider: _QuestionProvider) -> ExecutorFactory:
    async def factory(request: ExecutorRequest) -> RunExecutor:
        assert request.execution and request.execution.locale == "en-US"
        assert request.input_text == ("3" if provider.requests else "请用中文回答。")
        return _question_executor(request, provider, ToolRegistry())

    return factory


async def _wait_for_question(
    tenant: TenantContext, fake_resolve: FakeResolveClient, payload: dict[str, Any],
    factory: ExecutorFactory, settings: PlatformSettingsClient,
) -> uuid.UUID:
    from contextlib import aclosing

    from muad_agent_runtime.application.run_service import RunService
    from muad_contracts import RunRequest

    async with get_session_factory()() as session, asyncio.timeout(20):
        service = RunService(
            session, fake_resolve, "test-instance", executor_factory=factory, settings_client=settings,
            supervisor=app.state.execution_supervisor,
        )
        started = await service.start(RunRequest.model_validate(payload), tenant.tenant_id)
        # Waiting for user input leaves the Run open. Stop reading at the same boundary as Gateway.
        async with aclosing(started.events) as stream:
            async for event in stream:
                if event.type == "run.stage" and event.data.get("stage") == "WAITING_INPUT":
                    return started.run_id
            pytest.fail("the first submission did not reach the question")


@pytest.mark.parametrize(("params", "temperature", "limit"), MODEL_PARAM_CASES)
async def test_answering_three_uses_original_default_after_console_change(
    client: AsyncClient, tenant: TenantContext, fake_resolve: FakeResolveClient,
    params: dict[str, object], temperature: float | None, limit: int | None,
) -> None:
    from muad_agent_runtime.api.deps import get_platform_settings_client
    from muad_contracts.platform_settings import PlatformSettingsSnapshot

    class Settings:
        locale = "en-US"

        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
            return PlatformSettingsSnapshot(revision=1, settings={"locale": {"default_locale": self.locale}})

    settings = Settings()
    model = fake_resolve.response.model
    model.params.clear()
    model.params.update(params)
    provider = _QuestionProvider(content="Building MSSP first.")
    factory = _question_factory(provider)
    app.dependency_overrides[get_platform_settings_client] = lambda: settings
    app.dependency_overrides[get_executor_factory] = lambda: factory
    payload = _payload(tenant)
    payload["channel"].update(external_user_id="user-1", external_conversation_id="chat-1")
    payload["message"]["text"] = "请用中文回答。"
    run_id = await _wait_for_question(tenant, fake_resolve, payload, factory, settings)
    settings.locale = "zh-CN"
    model.params.update(temperature=0.8, max_tokens=45)
    payload["message"].update(id=f"msg-{uuid.uuid4()}", text="3")
    response = await client.post("/v1/runs", json=payload, headers=_headers(tenant))
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[0]["run_id"] == str(run_id)
    assert [e["data"]["reply_locale"] for e in events if e["type"] == "run.reply_locale"] == ["en-US"]
    first, second = provider.requests
    for request in (first, second):
        assert_model_params(request, params, temperature, limit)
    assert "Use Chinese (zh-CN)" in str(first.messages[0].content)
    assert "Use English (en-US)" in str(second.messages[0].content)
    selection = 'selected=3: "Build MSSP first, keep MSSW as a placeholder"'
    assert any(selection in str(m.content) for m in second.messages), second.messages


async def _skill_submissions(tenant: TenantContext, run_id: uuid.UUID) -> list[tuple[object, str]]:
    from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox, ToolOperation
    from sqlalchemy import select

    async with get_session_factory()() as session:
        submissions = (await session.execute(
            select(ToolOperation.submission_json, ToolControlOutbox.command)
            .outerjoin(ToolControlOutbox, ToolControlOutbox.operation_id == ToolOperation.id)
            .where(ToolOperation.tenant_id == tenant.tenant_id, ToolOperation.run_id == run_id)
        )).all()
    return [(body["input"], command) for body, command in submissions]


def _worker_ack(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    operation = body["runtime_operation"]
    return httpx.Response(200, json={"data": {
        "task_id": str(uuid.uuid4()), "status": "QUEUED", "source_run_id": body["source_run_id"],
        "actor_user_id": body["actor_user_id"], "source_operation_id": operation["operation_id"],
        "source_tool_call_id": operation["source_tool_call_id"], "snapshot_hash": body["snapshot_hash"],
    }})


def _submission_provider(skill: ResolvedSkill, action: str) -> ScriptedModelProvider:
    from muad_agent_core.model import ModelToolCall

    from tests.kernel_adapter_contract import text_reply, tool_call_reply

    ask = ModelToolCall(id="ask", name="ask_user", arguments={"question": "确认 preflight(message=hi)？"})
    execute = ModelToolCall(id="run", name="execute", arguments={
        "target": "skill", "skill_key": skill.key, "input": {"message": "hi"},
    })
    calls = (execute, ModelToolCall(id="other", name="current_time")) if action == "mixed" else (execute,)
    replies = [] if action == "reject" else [tool_call_reply(*calls)]
    return ScriptedModelProvider([tool_call_reply(ask), *replies, text_reply("模型后续回复")])


@pytest.mark.parametrize(
    "action", ["reject", "pending", "accepted", "mixed", "webchat", "english", "unrouted"],
)
async def test_async_skill_after_user_answer(
    client: AsyncClient, tenant: TenantContext, fake_resolve: FakeResolveClient, tmp_path: Path, action: str,
) -> None:
    """受理后的独立提交以回执结束，未知提交或混合调用仍需后续处理。"""
    skill = _skill({"invocation_contract": CONTRACT})
    fake_resolve.response.skills[:] = [skill]
    provider = _submission_provider(skill, action)
    answer = {"reject": "拒绝执行", "english": "确认执行，请用英文回答。"}.get(action, "确认执行")

    async def factory(request: ExecutorRequest) -> RunExecutor:
        context = request.run_context
        assert context and context.delivery_route
        if action == "webchat":
            context = dataclasses.replace(context, entry_channel="WEBCHAT")
        elif action == "unrouted" and provider.requests:
            context = dataclasses.replace(context, delivery_route=None)
        request = dataclasses.replace(request, run_context=context)
        registry = build_registry(
            request=request, cache=_cache(tmp_path), audit_writer=None, mcp_adapter=None,
            task_submitter=DurableTaskSubmitter(get_session_factory(), dispatcher),
        )
        return _question_executor(request, provider, registry)

    app.dependency_overrides[get_executor_factory] = lambda: factory
    payload = _payload(tenant)
    payload["channel"].update(external_user_id="user-1", external_conversation_id="chat-1")
    payload["message"]["text"] = "用 preflight 执行 message=hi"
    transport = httpx.MockTransport((lambda _: httpx.Response(503)) if action == "pending" else _worker_ack)
    async with httpx.AsyncClient(transport=transport) as worker:
        dispatcher = ControlDispatcher(get_session_factory(), worker, "http://worker")
        settings = NullPlatformSettingsClient()
        run_id = await _wait_for_question(tenant, fake_resolve, payload, factory, settings)
        assert await _skill_submissions(tenant, run_id) == []
        payload["message"].update(id=f"msg-{uuid.uuid4()}", text=answer)
        response = await client.post("/v1/runs", json=payload, headers=_headers(tenant))
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[-1]["run_id"] == str(run_id) and events[-1]["type"] == "run.completed"
    assert any(answer in str(message.content) for message in provider.requests[1].messages)
    expected = [] if action == "reject" else [({"message": "hi"}, "SUBMIT")]
    assert await _skill_submissions(tenant, run_id) == expected
    accepted = [e["data"]["task_id"] for e in events if e["type"] == "task.accepted"]
    assert len(accepted) == int(action not in {"reject", "pending"})
    if action in {"accepted", "english"}:
        assert provider.call_count == 2
        assert accepted[0] in events[-1]["data"]["final_text"]
        prefix = "Background task submitted" if action == "english" else "后台任务已提交"
        assert events[-1]["data"]["final_text"].startswith(prefix)
    else:
        assert events[-1]["data"]["final_text"] == "模型后续回复"


async def test_executor_request_carries_resolved_skills(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    seen: list[ExecutorRequest] = []

    async def factory(request: ExecutorRequest) -> RunExecutor:
        seen.append(request)
        return FakeExecutor(request)

    app.dependency_overrides[get_executor_factory] = lambda: factory
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))

    assert response.status_code == 200
    assert [skill.key for skill in seen[0].skills] == [skill.key for skill in resolved.skills]


async def test_provider_failure_yields_run_failed_with_mapped_code(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    app.dependency_overrides[get_executor_factory] = lambda: _factory(
        StaticProvider(error=ModelUnavailableError("model down")),
        retries=1,
    )
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))

    events = parse_sse(response.text)
    assert events[-1]["type"] == "run.failed"
    assert events[-1]["data"]["status"] == "FAILED"
    assert events[-1]["data"]["error_code"] == "MODEL_CALL_OUTCOME_UNKNOWN"

    run_id = uuid.UUID(events[0]["run_id"])
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        assert run.status == "FAILED"
        assert run.error_code == "MODEL_CALL_OUTCOME_UNKNOWN"
        assert run.error_message is not None
        assert run.error_message == "MODEL_CALL_OUTCOME_UNKNOWN"


async def test_executor_factory_failure_yields_run_failed_with_mapped_code(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    async def failing_factory(request: ExecutorRequest) -> RunExecutor:
        raise AppError(ErrorCode.CREDENTIAL_MISSING)

    app.dependency_overrides[get_executor_factory] = lambda: failing_factory
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))

    events = parse_sse(response.text)
    assert events[-1]["type"] == "run.failed"
    assert events[-1]["data"]["error_code"] == "CREDENTIAL_MISSING"

    run_id = uuid.UUID(events[0]["run_id"])
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        assert run.status == "FAILED"
        assert run.error_code == "CREDENTIAL_MISSING"


def _model(api_key: str | None) -> ResolvedModel:
    return ResolvedModel(
        id=uuid.uuid4(),
        revision=1,
        model_id="gpt-4o-mini",
        base_url="https://llm.test/v1",
        api_key=api_key,
    )


async def test_model_api_key_reads_from_db_field() -> None:
    secret = await resolve_model_api_key(_model("sk-from-db"))

    assert isinstance(secret, SecretValue)
    assert secret.value == "sk-from-db"
    assert secret.version == "db"


async def test_missing_model_api_key_maps_to_credential_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MODEL_API_KEY", raising=False)

    with pytest.raises(AppError) as error:
        await resolve_model_api_key(_model(None))

    assert error.value.code == "CREDENTIAL_MISSING"


async def test_no_env_fallback_for_missing_model_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API-09 契约：密钥清空必须 CREDENTIAL_MISSING，不得退回环境变量。"""
    monkeypatch.setenv("MODEL_API_KEY", "sk-dev")

    with pytest.raises(AppError) as error:
        await resolve_model_api_key(_model(None))

    assert error.value.code == "CREDENTIAL_MISSING"


def test_effective_skills_enter_the_model_prompt() -> None:
    """生效 Skill 必须进入 `AgentRunRequest.skills`，从而进入模型的系统提示词。

    回归（2026-10-01 排查）：`_build_run_request` 此前漏传 `skills=`，
    `DefaultPromptBuilder` 的 `## Available skills` 段因此恒为空 —— 技能明明已授权给该
    用户，模型却不知道它存在。症状：用自然语言问「你有哪些技能」时，模型只能回答
    「我无法列出，请把 skill key 告诉我」，只有用户报出 key 才可能用上技能。
    """
    skill = ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="demo-skill",
        name="Demo Skill",
        description="做演示用",
        version="1.0.0",
        checksum="sha256:" + "0" * 64,
        storage_key="skills/a/b/skill.zip",
        frontmatter={"platform_label": "演示"},
        source="ADMIN",
        risk_level="normal",
    )

    async def _never_cancelled() -> bool:
        return False

    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="demo", revision=1, instructions="be helpful"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="hi",
        is_cancel_requested=_never_cancelled,
        skills=(skill,),
    )
    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=StaticProvider(content="ok"), registry=ToolRegistry()),
        request=request,
    )

    run_request = executor._build_run_request()
    assert [(item.key, item.name, item.platform_label) for item in run_request.skills] == [
        ("demo-skill", "Demo Skill", "演示")
    ]

    system = DefaultPromptBuilder().build(
        instructions=run_request.instructions, skills=run_request.skills
    )
    assert "## Available skills" in system
    assert "demo-skill" in system and "做演示用" in system


def _oversized_catalog_executor() -> tuple[AgentRunnerExecutor, tuple[ResolvedSkill, ...]]:
    skills = tuple(
        ResolvedSkill(
            skill_id=uuid.uuid4(),
            artifact_id=uuid.uuid4(),
            key=f"skill-{index:03d}",
            name="Demo Skill",
            description="说明" * 40,
            version="1.0.0",
            checksum="sha256:" + "0" * 64,
            storage_key=f"skills/{index}/1.0.0/skill.zip",
            source="ADMIN",
        )
        for index in range(MAX_CATALOG_ENTRIES + 5)
    )

    async def _never_cancelled() -> bool:
        return False

    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="demo", revision=1, instructions="be helpful"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="hi",
        is_cancel_requested=_never_cancelled,
        skills=skills,
    )
    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=StaticProvider(content="ok"), registry=ToolRegistry()),
        request=request,
    )

    return executor, skills


def test_skill_catalog_is_bounded_and_the_drop_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """生效技能再多，系统提示里的目录也**有界**——它是上下文里唯一只增不减的部分。

    被丢掉的必须留痕：模型看不见 key 就等于那个技能不存在（仍可 `search_skills` 找到）。
    """
    executor, skills = _oversized_catalog_executor()
    rendered: list[str] = []

    def track(skill: PromptSkill) -> str:
        rendered.append(skill.key)
        return render_skill_entry(skill)

    monkeypatch.setattr(builder, "render_skill_entry", track)
    with caplog.at_level(logging.WARNING, logger="muad_agent_runtime.application.executor"):
        run_request = executor._build_run_request()

    [warning] = [r for r in caplog.records if r.getMessage() == "skill_catalog_truncated"]
    visible = len(skills) - vars(warning)["dropped_count"]
    assert vars(warning)["first_dropped_skill"] == skills[visible].key
    expected = [skill.key for skill in skills[: visible + 1]]
    assert rendered == expected

    # 装配点仍拿到**全量**（`load_skill` / `search_skills` 靠它才对所有技能有效）
    assert len(run_request.skills) == MAX_CATALOG_ENTRIES + 5

    system = DefaultPromptBuilder().build(
        instructions=run_request.instructions, skills=run_request.skills
    )
    assert render_skill_entry(prompt_skill(skills[0])) in system
    assert render_skill_entry(prompt_skill(skills[-1])) not in system
    assert CATALOG_TRUNCATED_NOTE in system
    # 全量渲染约 20 KiB，收口后必须落在目录预算内
    assert len(system.encode("utf-8")) < 9000
    assert rendered == expected
    assert run_request.skills == tuple(map(prompt_skill, skills))


class WindowLimitProvider:
    def __init__(self) -> None:
        self.model_calls = 0
        self.tool_calls: list[str] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        from muad_agent_core.model import ModelToolCall

        self.model_calls += 1
        if self.model_calls > 1:
            assert not request.tools
            return ModelResponse(content="已有一份可用结果。", finish_reason="stop")
        return ModelResponse(
            content="先看已取得的数据。", finish_reason="tool_calls",
            tool_calls=(ModelToolCall(id="window-query", name="execute", arguments={}),),
        )

    async def stream(self, request: ModelRequest, on_delta) -> ModelResponse:
        response = await self.complete(request)
        await on_delta(response.content)
        return response


def _window_executor_factory(provider: WindowLimitProvider, artifact_root) -> ExecutorFactory:
    from muad_agent_core.skill import SkillExecutionResult, SkillExecutionStatus
    from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolExecutionPipeline
    from muad_agent_runtime.application.attachments.output_service import OutputArtifactWriter, OutputScope
    from muad_agent_runtime.application.executor import _audit_writer_for, _recorder_for, _window_limit_reply
    from muad_agent_runtime.application.skill_tools import _window_limited_result

    async def factory(request: ExecutorRequest) -> RunExecutor:
        context = request.run_context
        assert context is not None
        writer = OutputArtifactWriter(
            artifact_root=artifact_root, session_factory=get_session_factory,
            scope=OutputScope(
                context.tenant_id, context.run_id, context.conversation_id, user_id=context.user_id,
            ),
        )

        async def handler(_args, *, call):
            provider.tool_calls.append(call.call_id)
            row = await writer.save(
                b"available result", filename="partial.txt", media_type="text/plain", kind="DOCUMENT",
            )
            assert (artifact_root / row.storage_key).read_bytes() == b"available result"
            return _window_limited_result(
                SkillExecutionResult(
                    status=SkillExecutionStatus.FAILED, exit_code=79, platform_window_limited=True,
                ),
                [{"artifact_id": row.id, "relative_path": "partial.txt", "checksum": row.checksum,
                  "size": row.size}],
            )

        registry = ToolRegistry()
        registry.register(ToolDefinition("execute", "execute", {"type": "object"}, ToolEffect.READ, handler))
        recorder = _recorder_for(request, _audit_writer_for(request), None)
        runner = AgentRunner(
            provider=provider, registry=registry, window_limit_reply=_window_limit_reply,
            tool_pipeline=ToolExecutionPipeline(registry=registry, audit=recorder),
            tool_round_results=recorder,
        )
        return AgentRunnerExecutor(runner=runner, request=request)

    return factory


async def _inspect_limited_run(run_id: uuid.UUID) -> RunRecord:
    from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, ToolCallAudit
    from sqlalchemy import select

    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None and run.status == "COMPLETED"
        stored = {
            kind: payload for kind, payload in await session.execute(select(
                CanonicalEvent.event_type, CanonicalEvent.payload_json,
            ).where(CanonicalEvent.run_id == run_id))
        }
        assert stored["TOOL_CALL"]["outcome"]["business_status"] == "RATE_LIMITED"
        assert stored["TOOL_CALL"]["outcome"]["error_code"] == "LOCAL_RATE_LIMITED"
        refs = stored["ASSISTANT_MESSAGE"]["attachments"]
        assert [(item["filename"], item["version"]) for item in refs] == [("partial.txt", 1)]
        audit = await session.scalar(select(ToolCallAudit).where(
            ToolCallAudit.run_id == run_id, ToolCallAudit.tool_call_id == "window-query",
        ))
        assert audit is not None
        assert (audit.status, audit.business_status, audit.error_code) == (
            "OK", "RATE_LIMITED", "LOCAL_RATE_LIMITED",
        )
        session.expunge(run)
    return run


@pytest.mark.integration
async def test_checkpoint_inherits_only_unverified_writes_in_the_same_tenant(client, tenant):
    from muad_agent_core.agent.termination import FailureState
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
    from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent

    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    assert response.status_code == 200
    run_id = uuid.UUID(parse_sse(response.text)[0]["run_id"])
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        prior_run = uuid.uuid4()
        for seq, target, owner in (
            (1000, "known", run.tenant_id),
            (1002, "unknown", run.tenant_id),
            (1004, "foreign", "other-tenant"),
        ):
            common = dict(tenant_id=owner, conversation_id=run.conversation_id, run_id=prior_run)
            session.add(CanonicalEvent(
                **common, seq=seq, event_type="TOOL_CALL", payload_json={
                    "state": "STARTED", "tool_call_id": target, "name": "execute", "effect": "EXTERNAL",
                    "retry_safety": "NON_RETRYABLE", "write_targets": [target],
                },
            ))
            session.add(CanonicalEvent(
                **common, seq=seq + 1, event_type="TOOL_CALL", payload_json={
                    "state": "COMPLETED", "tool_call_id": target, "handler_entered": True,
                    "outcome": {"failure_layer": "TOOL" if target == "known" else "NONE",
                                "outcome_known": target == "known"},
                },
            ))
        session.expunge(run)
        await session.commit()

    run.lease_owner = "recovery-test"
    restored, _, _ = await execution_checkpoint(get_session_factory(), run)

    assert FailureState.from_payload(restored.failure_state).unknown_write_targets == {"unknown"}


@pytest.mark.integration
async def test_window_limited_chat_completes_and_recovers_with_registered_output(client, tenant, tmp_path):
    from muad_agent_core.agent import AgentRunRequest
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
    from muad_agent_runtime.application.executor import _window_limit_reply

    provider = WindowLimitProvider()
    app.dependency_overrides[get_executor_factory] = lambda: _window_executor_factory(provider, tmp_path)
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[-1]["type"] == "run.completed"
    assert events[-1]["data"]["status"] == "COMPLETED"
    expected = "先看已取得的数据。\n\n已有一份可用结果。\n\n" + _window_limit_reply("zh-CN")
    assert events[-1]["data"]["final_text"] == expected
    assert "".join(event["data"]["delta"] for event in events if event["type"] == "message.delta") == expected
    assert not any(event["type"] == "message.snapshot" for event in events)
    run = await _inspect_limited_run(uuid.UUID(events[0]["run_id"]))

    from muad_agent_core.model.errors import ModelOutcomeUnknown
    from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent
    from sqlalchemy import func, select, update

    run.execution_epoch = 2
    run.lease_owner = "recovery-test"
    # A completed Run has already spent its one window answer. Reopening cannot send it again.
    with pytest.raises(ModelOutcomeUnknown):
        await execution_checkpoint(get_session_factory(), run)
    assert provider.model_calls == 2
    # Replay the earlier crash boundary in a rolled-back transaction, before that request started.
    async with get_session_factory()() as session:
        scope = (CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id)
        start = await session.scalar(select(func.max(CanonicalEvent.seq)).where(
            *scope, CanonicalEvent.event_type == "MODEL_CALL_STARTED",
        ))
        assert start is not None
        await session.execute(update(CanonicalEvent).where(
            *scope, CanonicalEvent.seq >= start,
        ).values(is_deleted=True))
        restored, _, _ = await execution_checkpoint(get_session_factory(), run, read_session=session)
    assert restored.recovered_window_limit
    recovered = await AgentRunner(
        provider=provider, registry=ToolRegistry(), window_limit_reply=_window_limit_reply,
    ).run(AgentRunRequest(model_id="test", instructions="test", reply_locale="en-US"), checkpoint=restored)
    body, _, _ = expected.rpartition(_window_limit_reply("zh-CN"))
    assert recovered.final_text == body + _window_limit_reply("en-US")
    assert provider.model_calls == 3
    assert provider.tool_calls == ["window-query"]


@pytest.mark.unit
async def test_cancel_event_aborts_inflight_tool_without_tool_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import muad_agent_runtime.application.executor as executor_module
    from muad_agent_core.model import ModelToolCall
    from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolResult

    monkeypatch.setattr(executor_module, "CANCEL_POLL_INTERVAL_SEC", 0.01)
    entered, aborted = asyncio.Event(), asyncio.Event()
    cancelled = {"value": False}

    async def is_cancel_requested() -> bool:
        return cancelled["value"]

    async def slow(arguments: Any, *, call: Any) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        finally:
            aborted.set()
        return ToolResult("late")

    class ToolProvider:
        calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(ModelToolCall(id="slow-1", name="slow", arguments={}),),
            )

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("slow", "slow", {"type": "object"}, ToolEffect.READ, slow)
    )
    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="demo", revision=1, instructions="be helpful"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=is_cancel_requested,
    )
    provider = ToolProvider()
    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=provider, registry=registry), request=request
    )

    async def consume() -> list[Any]:
        return [event async for event in executor.run()]

    task = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 1.0)
    cancelled["value"] = True
    events = await asyncio.wait_for(task, 2.0)
    assert aborted.is_set()
    assert provider.calls == 1
    assert not any(event.type == "tool.completed" for event in events)


@pytest.mark.unit
async def test_parallel_cancel_event_aborts_all_tools_without_exception_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import muad_agent_runtime.application.executor as executor_module
    from muad_agent_core.model import ModelToolCall
    from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolResult

    monkeypatch.setattr(executor_module, "CANCEL_POLL_INTERVAL_SEC", 0.01)
    started = {"one": asyncio.Event(), "two": asyncio.Event()}
    cleaned = {"one": asyncio.Event(), "two": asyncio.Event()}
    cancelled = {"value": False}

    async def is_cancel_requested() -> bool:
        return cancelled["value"]

    def slow_handler(name: str, delay: float):
        async def slow(arguments: Any, *, call: Any) -> ToolResult:
            started[name].set()
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(delay)
                cleaned[name].set()
            return ToolResult("late")

        return slow

    class ToolProvider:
        calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(
                    ModelToolCall(id="slow-1", name="one", arguments={}),
                    ModelToolCall(id="slow-2", name="two", arguments={}),
                ),
            )

    registry = ToolRegistry()
    for name, delay in (("one", 0.01), ("two", 0.15)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=slow_handler(name, delay),
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="demo", revision=1, instructions="be helpful"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=is_cancel_requested,
    )
    provider = ToolProvider()
    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=provider, registry=registry, parallel_limit=4),
        request=request,
    )

    async def consume() -> list[Any]:
        return [event async for event in executor.run()]

    task = asyncio.create_task(consume())
    await asyncio.wait_for(
        asyncio.gather(started["one"].wait(), started["two"].wait()), 1.0
    )
    cancelled["value"] = True
    events = await asyncio.wait_for(task, 2.0)
    assert cleaned["one"].is_set() and cleaned["two"].is_set()
    assert provider.calls == 1
    assert not any(event.type == "tool.completed" for event in events)


@pytest.mark.unit
async def test_outer_consumer_cancel_during_tool_cleanup_does_not_deadlock() -> None:
    from muad_agent_core.model import ModelToolCall
    from muad_agent_core.tools import (
        ToolDefinition,
        ToolEffect,
        ToolExecutionPipeline,
        ToolResult,
    )

    entered = asyncio.Event()
    cleanup_started = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    cleaned = asyncio.Event()
    audits: list[Any] = []
    closed = {"value": False}

    class _Audit:
        def prepare(self, call: Any) -> None:
            pass

        async def record(self, event: Any) -> None:
            audits.append(event)

    async def slow(arguments: Any, *, call: Any) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cleanup_started.set()
            await asyncio.sleep(0.05)
            cleaned.set()
            return ToolResult("confirmed-after-cancel")
        return ToolResult("unexpected")

    class ToolProvider:
        calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(ModelToolCall(id="slow-1", name="slow", arguments={}),),
            )

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("slow", "slow", {"type": "object"}, ToolEffect.READ, slow)
    )
    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="demo", revision=1, instructions="be helpful"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=_not_cancelled,
    )
    provider = ToolProvider()
    runner = AgentRunner(
        provider=provider,
        registry=registry,
        tool_pipeline=ToolExecutionPipeline(registry=registry, audit=_Audit()),
    )

    async def close() -> None:
        close_started.set()
        await release_close.wait()
        closed["value"] = True

    executor = AgentRunnerExecutor(runner=runner, request=request, close=close)

    async def consume() -> None:
        async for _event in executor.run():
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 1.0)
    consumer.cancel("consumer-stop")
    await asyncio.wait_for(cleanup_started.wait(), 1.0)
    consumer.cancel("again")
    await asyncio.wait_for(close_started.wait(), 1.0)
    consumer.cancel("close-again")
    release_close.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(consumer, 1.0)
    assert str(caught.value) == "consumer-stop"
    assert cleaned.is_set()
    assert [event.status for event in audits] == ["SUCCEEDED"]
    assert closed["value"] is True


async def _not_cancelled() -> bool:
    return False


@pytest.mark.unit
async def test_first_cancel_during_normal_close_propagates_after_cleanup() -> None:
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    closed = {"value": False}

    class Provider:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            del request
            return ModelResponse(content="done", finish_reason="stop")

    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="close-owner", revision=1, instructions=""),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=_not_cancelled,
    )

    async def close() -> None:
        close_started.set()
        await release_close.wait()
        closed["value"] = True

    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=Provider(), registry=ToolRegistry()),
        request=request,
        close=close,
    )

    async def consume() -> None:
        async for _event in executor.run():
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(close_started.wait(), 2.0)
    consumer.cancel("shutdown")
    await asyncio.sleep(0)
    release_close.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(consumer, 2.0)
    assert str(caught.value) == "shutdown"
    assert closed["value"] is True
    assert consumer.cancelled()


@pytest.mark.unit
async def test_first_cancel_when_close_finishes_same_tick_propagates() -> None:
    closed = {"value": False}
    holder: dict[str, asyncio.Task[None]] = {}

    class Provider:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            del request
            return ModelResponse(content="done", finish_reason="stop")

    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="close-race", revision=1, instructions=""),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=_not_cancelled,
    )

    async def close() -> None:
        holder["task"].cancel("shutdown-race")
        closed["value"] = True

    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=Provider(), registry=ToolRegistry()),
        request=request,
        close=close,
    )

    async def consume() -> None:
        async for _event in executor.run():
            pass

    consumer = asyncio.create_task(consume())
    holder["task"] = consumer
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(consumer, 2.0)
    assert str(caught.value) == "shutdown-race"
    assert closed["value"] is True
    assert consumer.cancelled()


@pytest.mark.unit
async def test_cancel_probe_failure_still_cancels_cleans_and_preserves_cancel() -> None:
    from muad_agent_core.model import ModelToolCall
    from muad_agent_core.tools import (
        ToolDefinition,
        ToolEffect,
        ToolExecutionPipeline,
        ToolResult,
    )

    entered = asyncio.Event()
    probe_failed = asyncio.Event()
    cleanup_started = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    cleaned = asyncio.Event()
    audits: list[Any] = []
    drained: list[str] = []
    closed = {"value": False}

    async def broken_cancel_probe() -> bool:
        probe_failed.set()
        raise RuntimeError("cancel-probe-db-down")

    async def persist_drained(events: Any) -> None:
        drained.extend(event.type for event in events)

    class _Audit:
        def prepare(self, call: Any) -> None:
            pass

        async def record(self, event: Any) -> None:
            audits.append(event)

    async def slow(arguments: Any, *, call: Any) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cleanup_started.set()
            await asyncio.sleep(0.02)
            cleaned.set()
            return ToolResult("confirmed-after-cancel")
        return ToolResult("unexpected")

    class ToolProvider:
        calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(ModelToolCall(id="slow-probe", name="slow", arguments={}),),
            )

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("slow", "slow", {"type": "object"}, ToolEffect.READ, slow)
    )
    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="probe-fail", revision=1, instructions="help"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=broken_cancel_probe,
        persist_drained_events=persist_drained,
    )
    provider = ToolProvider()
    runner = AgentRunner(
        provider=provider,
        registry=registry,
        tool_pipeline=ToolExecutionPipeline(registry=registry, audit=_Audit()),
    )

    async def close() -> None:
        close_started.set()
        await release_close.wait()
        closed["value"] = True

    executor = AgentRunnerExecutor(runner=runner, request=request, close=close)

    async def consume() -> None:
        async for _event in executor.run():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(
            asyncio.gather(entered.wait(), probe_failed.wait()), 2.0
        )
        await asyncio.sleep(0)
        consumer.cancel("consumer-stop")
        await asyncio.wait_for(cleanup_started.wait(), 2.0)
        await asyncio.wait_for(close_started.wait(), 2.0)
        release_close.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(consumer, 2.0)
        assert str(caught.value) == "consumer-stop"
        assert cleaned.is_set()
        assert closed["value"] is True
        assert "tool.completed" in drained
        assert [event.status for event in audits] == ["SUCCEEDED"]
        assert provider.calls == 1
    finally:
        release_close.set()
        if not consumer.done():
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer


def _probe_executor(probe: Any, *, name: str) -> AgentRunnerExecutor:
    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key=name, revision=1, instructions="help"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=probe,
    )
    return AgentRunnerExecutor(
        runner=AgentRunner(provider=StaticProvider(content="ok"), registry=ToolRegistry()),
        request=request,
    )


@pytest.mark.unit
async def test_cancel_probe_transient_failure_recovers_and_cancels_inflight_tool(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import muad_agent_runtime.application.executor as executor_module
    from muad_agent_core.model import ModelToolCall
    from muad_agent_core.tools import ToolDefinition, ToolEffect, ToolResult

    monkeypatch.setattr(executor_module, "CANCEL_POLL_INTERVAL_SEC", 0.02)
    entered, failed, aborted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    state = {"cancelled": False, "calls": 0}

    async def is_cancel_requested() -> bool:
        state["calls"] += 1
        if state["calls"] == 1:
            failed.set()
            raise RuntimeError("transient-cancel-probe-db-error")
        return bool(state["cancelled"])

    async def slow(arguments: Any, *, call: Any) -> ToolResult:
        del arguments, call
        entered.set()
        try:
            await asyncio.sleep(30)
        finally:
            aborted.set()
        return ToolResult("late")

    class ToolProvider:
        calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(ModelToolCall(id="slow-recover", name="slow", arguments={}),),
            )

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("slow", "slow", {"type": "object"}, ToolEffect.READ, slow)
    )
    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="probe-recover", revision=1, instructions="help"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
        ),
        input_text="run",
        is_cancel_requested=is_cancel_requested,
    )
    provider = ToolProvider()
    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=provider, registry=registry), request=request
    )

    async def consume() -> list[Any]:
        return [event async for event in executor.run()]

    with caplog.at_level(logging.WARNING, logger="muad_agent_runtime.application.executor"):
        task = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), 2.0)
        await asyncio.wait_for(failed.wait(), 2.0)
        for _ in range(50):
            if "cancel_probe_failed" in caplog.text:
                break
            await asyncio.sleep(0.01)
        assert "cancel_probe_failed" in caplog.text
        assert not aborted.is_set()
        state["cancelled"] = True
        events = await asyncio.wait_for(task, 2.0)
    assert aborted.is_set()
    assert state["calls"] >= 2
    assert provider.calls == 1
    assert not any(event.type == "tool.completed" for event in events)


@pytest.mark.unit
async def test_poll_cancel_continuous_failures_backoff_and_recover(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import muad_agent_runtime.application.executor as executor_module

    real_sleep = asyncio.sleep
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(executor_module, "CANCEL_POLL_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(executor_module, "CANCEL_POLL_BACKOFF_MAX_FACTOR", 4)
    monkeypatch.setattr(executor_module.asyncio, "sleep", fake_sleep)
    calls = 0

    async def is_cancel_requested() -> bool:
        nonlocal calls
        calls += 1
        if calls <= 6:
            raise RuntimeError("db-down")
        return True

    executor = _probe_executor(is_cancel_requested, name="probe-backoff")
    cancelled = asyncio.Event()
    with caplog.at_level(logging.WARNING, logger="muad_agent_runtime.application.executor"):
        task = asyncio.create_task(executor._poll_cancel(cancelled))
        done, _ = await asyncio.wait({task}, timeout=1.0)
        assert task in done
        await task
    assert cancelled.is_set()
    assert calls == 7
    assert delays == pytest.approx([0.01, 0.02, 0.04, 0.04, 0.04, 0.04])
    warnings = [r for r in caplog.records if "cancel_probe_failed" in r.getMessage()]
    assert len(warnings) == 6


@pytest.mark.unit
async def test_poll_cancel_propagates_cancelled_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def is_cancel_requested() -> bool:
        raise asyncio.CancelledError("probe-cancelled")

    executor = _probe_executor(is_cancel_requested, name="probe-cancelled")
    with caplog.at_level(logging.WARNING, logger="muad_agent_runtime.application.executor"):
        with pytest.raises(asyncio.CancelledError) as caught:
            await executor._poll_cancel(asyncio.Event())
    assert str(caught.value) == "probe-cancelled"
    assert "cancel_probe_failed" not in caplog.text


@pytest.mark.unit
async def test_poll_cancel_cancellation_during_backoff_propagates(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import muad_agent_runtime.application.executor as executor_module

    real_sleep = asyncio.sleep
    sleeping = asyncio.Event()

    async def observed_sleep(delay: float) -> None:
        sleeping.set()
        await real_sleep(delay)

    monkeypatch.setattr(executor_module, "CANCEL_POLL_INTERVAL_SEC", 5.0)
    monkeypatch.setattr(executor_module.asyncio, "sleep", observed_sleep)

    async def is_cancel_requested() -> bool:
        raise RuntimeError("db-down")

    executor = _probe_executor(is_cancel_requested, name="probe-backoff-cancel")
    with caplog.at_level(logging.WARNING, logger="muad_agent_runtime.application.executor"):
        poller = asyncio.create_task(executor._poll_cancel(asyncio.Event()))
        await asyncio.wait_for(sleeping.wait(), 1.0)
        poller.cancel("cleanup-cancel")
        with pytest.raises(asyncio.CancelledError) as caught:
            await poller
    assert str(caught.value) == "cleanup-cancel"
    assert len([r for r in caplog.records if "cancel_probe_failed" in r.getMessage()]) == 1


@pytest.mark.unit
async def test_cancel_poll_with_real_cancel_probe_backs_off_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    import muad_agent_runtime.application.executor as executor_module
    import muad_agent_runtime.application.run_service as run_service_module

    clock = {"now": 0.0}

    async def fake_sleep(delay: float) -> None:
        clock["now"] += delay

    monkeypatch.setattr(executor_module, "CANCEL_POLL_INTERVAL_SEC", 1.0)
    monkeypatch.setattr(executor_module, "CANCEL_POLL_BACKOFF_MAX_FACTOR", 32)
    monkeypatch.setattr(executor_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        run_service_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"]),
    )
    expected_query_times = [0.0, 1.0, 3.0, 7.0, 15.0, 31.0, 63.0, 95.0]

    def make_callbacks(
        hint_hit: bool, query_times: list[float]
    ) -> tuple[Any, Any]:
        async def hint_set() -> bool:
            return hint_hit

        async def check_db() -> bool:
            query_times.append(clock["now"])
            if len(query_times) <= 7:
                raise RuntimeError("db-down")
            return True

        return hint_set, check_db

    for redis_hint_hit in (True, False):
        clock["now"] = 0.0
        query_times: list[float] = []
        hint_set, check_db = make_callbacks(redis_hint_hit, query_times)
        probe = run_service_module._CancelProbe(
            hint_set=hint_set, check_db=check_db, fallback_sec=5.0
        )
        executor = _probe_executor(probe.check, name=f"real-probe-{redis_hint_hit}")
        cancelled = asyncio.Event()
        caplog.clear()
        with caplog.at_level(
            logging.WARNING, logger="muad_agent_runtime.application.executor"
        ):
            await executor._poll_cancel(cancelled)
        assert cancelled.is_set()
        assert query_times == expected_query_times
        assert (
            len([r for r in caplog.records if "cancel_probe_failed" in r.getMessage()])
            == 7
        )
