"""TASK-017 · 自然语言 Schedule 意图工具：只产 Draft、专用确认卡片、显式澄清。

真实边界：真实 `BackgroundTaskToolSet` 工具入口（ToolRegistry handler）→ 真实 Worker HTTP
（ASGI，含服务身份/租户/actor/agent/入口头与 `Idempotency-Key` 台账）→ 真实 PostgreSQL
（`task.*` 与 `runtime.canonical_event`）。不 mock 存储，也不 mock 工具协议。

关键断言（design §2.3.2 / §2.3.9 / §3.2.8 / §3.5.4 / §3.5.10）：

1. 三种模式都经 Draft：REMINDER/SKILL/AGENTIC 只写一条 PENDING Draft，Schedule/Revision/
   Fire/Execution 一条都不多；Skill 与 allowlist 只认本 Run 的有效 skill。
2. 同回合写一条普通助手消息（`ASSISTANT_MESSAGE` + `message.completed`，payload 带
   draft_id/hash/过期），重复工具调用重放同一条持久事件。
3. 模型面没有任何 create/confirm 入口：确认只能由用户下一轮回复「确认」触发受门禁工具
   （API-27），网关/模型都没有绕过入口，同轮自确认在协议层被拒绝（E-14）。
4. 缺时区就问用户（`SCHEDULE_TIMEZONE_REQUIRED`），多客户参数必须拆成多条 Draft（B-07）。
5. 生命周期目标按名字匹配：多条 = `SCHEDULE_AMBIGUOUS` + 候选，绝不静默挑一个；终态任务
   只能新建；同一次工具调用的重试携带同一个幂等身份。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_core.agent import AgentRunner
from muad_agent_core.model import ModelRequest, ModelResponse, ModelToolCall
from muad_agent_core.tools import ToolCall, ToolConcurrency, ToolEffect, ToolError, ToolRegistry
from muad_agent_runtime.application.draft_authorization import DraftActionAuthorization
from muad_agent_runtime.application.executor import AgentRunnerExecutor, ExecutorEvent, ExecutorRequest
from muad_agent_runtime.application.task_client import TaskSubmissionContext, WorkerTaskClient
from muad_agent_runtime.application.task_tools import BackgroundTaskToolSet
from muad_agent_runtime.infrastructure.db import get_session_factory as runtime_session_factory
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, Conversation
from muad_agent_tools.runtime.tasks import (
    ANSWER_TASK_TOOL,
    CANCEL_TASK_TOOL,
    CONFIRM_SCHEDULE_DRAFT_TOOL,
    DELETE_SCHEDULE_TOOL,
    DRAFT_SCHEDULE_TOOL,
    DRAFT_SCHEDULE_UPDATE_TOOL,
    GET_SCHEDULE_TOOL,
    LIST_DELIVERY_TARGETS_TOOL,
    LIST_SCHEDULES_TOOL,
    PAUSE_SCHEDULE_TOOL,
    REJECT_SCHEDULE_DRAFT_TOOL,
    RESUME_SCHEDULE_TOOL,
)
from muad_agent_worker.infrastructure.db import get_session_factory as worker_session_factory
from muad_agent_worker.main import app as worker_app
from muad_api import AppError
from muad_contracts import (
    DeliveryRouteInput,
    ResolvedAgent,
    ResolvedMcpServer,
    ResolvedModel,
    ResolvedSkill,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
    ScheduleGrantMaterials,
    ScheduleMode,
    ScheduleModelMaterials,
    ScheduleToolMaterials,
    SkillExecutionMode,
    delivery_target_key,
)
from muad_contracts.platform_settings import PlatformSettingsSnapshot
from sqlalchemy import text

from agent_runtime.conftest import TenantContext
from tests.internal_service import TOKEN

pytestmark = pytest.mark.integration

TZ = "Asia/Shanghai"
SKILL_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BASE_TIME = datetime(2026, 11, 15, 8, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------------------
# 外部边界桩：Console 的设置快照与只读材料解析（它们的实现由 TASK-005/TASK-010 覆盖）
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FakeSettingsClient:
    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(revision=1, settings={})


@dataclass(frozen=True, slots=True)
class _DefaultTimezoneClient:
    timezone: str

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(
            revision=1,
            settings={"locale": {"default_timezone": self.timezone}},
        )


@dataclass(frozen=True, slots=True)
class _FailingSettingsClient:
    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        raise AppError("COMMON_INTERNAL_ERROR")


@dataclass(slots=True)
class FakeMaterials:
    result: ScheduleAdmissionMaterials
    calls: list[tuple[str, ScheduleAdmissionRequest]] = field(default_factory=list)

    async def resolve_schedule_materials(
        self, tenant_id: str, payload: ScheduleAdmissionRequest
    ) -> ScheduleAdmissionMaterials:
        self.calls.append((tenant_id, payload))
        return self.result


def _agent() -> ResolvedAgent:
    return ResolvedAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="be brief")


def _model() -> ScheduleModelMaterials:
    return ScheduleModelMaterials(id=uuid.uuid4(), revision=1, model_id="gpt-4o-mini", protocol="OPENAI")


def _skill() -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=SKILL_ID,
        artifact_id=uuid.uuid4(),
        key="weekly-report",
        name="周报",
        description="Render a weekly report",
        version="1.0.0",
        checksum="sha256:" + "c" * 64,
        storage_key="skills/weekly-report.tar.gz",
        execution_mode=SkillExecutionMode.SYNC,
        risk_level="normal",
        frontmatter={
            "invocation_contract": {
                "version": 1,
                "invocation": "stdin",
                "schema": {
                    "type": "object",
                    "properties": {"body": {"type": "string"}},
                    "required": ["body"],
                    "additionalProperties": False,
                },
            }
        },
        source="ADMIN",
    )


def reminder_materials() -> ScheduleAdmissionMaterials:
    return ScheduleAdmissionMaterials(
        mode=ScheduleMode.REMINDER, agent=_agent(), model=_model(), settings_revision=1
    )


def skill_materials() -> ScheduleAdmissionMaterials:
    return ScheduleAdmissionMaterials(
        mode=ScheduleMode.SKILL,
        agent=_agent(),
        model=_model(),
        skills=[_skill()],
        grants=ScheduleGrantMaterials(agent_access=True, skill_ids=[SKILL_ID]),
        settings_revision=1,
    )


def agentic_materials(*tools: ScheduleToolMaterials) -> ScheduleAdmissionMaterials:
    return ScheduleAdmissionMaterials(
        mode=ScheduleMode.AGENTIC,
        agent=_agent(),
        model=_model(),
        skills=[_skill()],
        tools=list(tools),
        grants=ScheduleGrantMaterials(agent_access=True),
        settings_revision=1,
    )


# --------------------------------------------------------------------------------------
# 夹具与工具调用
# --------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def install_worker_boundaries(monkeypatch: pytest.MonkeyPatch) -> FakeMaterials:
    """安装设置快照与材料解析桩；每个用例可按模式替换 `result`。"""
    materials = FakeMaterials(reminder_materials())
    monkeypatch.setattr(worker_app.state, "schedule_materials_client", materials, raising=False)
    monkeypatch.setattr(worker_app.state, "platform_settings_client", FakeSettingsClient(), raising=False)
    return materials


@pytest.fixture
async def conversation(tenant: TenantContext) -> AsyncIterator[uuid.UUID]:
    """Run 所在的真实会话：Draft 卡片事件必须写进这里。"""
    conversation_id = uuid.uuid4()
    async with runtime_session_factory()() as session:
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                title="意图工具会话",
                status="ACTIVE",
                last_seq=0,
                last_message_at=BASE_TIME,
                create_time=BASE_TIME,
                update_time=BASE_TIME,
                is_deleted=False,
            )
        )
        await session.commit()
    try:
        yield conversation_id
    finally:
        await _purge_task_schema(tenant.tenant_id)


async def _purge_task_schema(tenant_id: str) -> None:
    """清理本租户的 task.* 行（循环 FK：先摘 Schedule→Revision 引用）。"""
    async with worker_session_factory()() as session, session.begin():
        await session.execute(
            text("UPDATE task.task_schedule SET current_revision_id = NULL WHERE tenant_id = :t"),
            {"t": tenant_id},
        )
        # 顺序按 FK：提交台账引用 Draft/Schedule，必须先行删除。
        for table in (
            "task_event",
            "task_submission",
            "task_schedule_draft",
            "task_schedule_revision",
            "task_schedule",
        ):
            await session.execute(text(f"DELETE FROM task.{table} WHERE tenant_id = :t"), {"t": tenant_id})


def _client() -> WorkerTaskClient:
    return WorkerTaskClient(
        "http://worker", service_token=TOKEN, transport=httpx.ASGITransport(app=worker_app)
    )


def _context(
    tenant: TenantContext,
    conversation_id: uuid.UUID,
    *,
    entry_channel: str | None = "WEBCHAT",
    run_id: uuid.UUID | None = None,
    input_text: str = "",
    input_message_id: str | None = None,
    draft_action: DraftActionAuthorization | None = None,
    locale: str = "zh-CN",
) -> TaskSubmissionContext:
    return TaskSubmissionContext(
        tenant_id=tenant.tenant_id,
        actor_user_id=tenant.platform_user_id,
        agent=ResolvedAgent(
            id=tenant.agent_id, key="agent", revision=1, instructions="hi", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(), revision=1, model_id="gpt-4o-mini", base_url="http://model", params={}
        ),
        skills=(_skill(),),
        # AGENT_TURN 的 tools_allow 只能收紧 owner 已有的工具；CRM 工具就是本 Run 的材料。
        mcp_servers=(
            ResolvedMcpServer(
                mcp_server_id=uuid.uuid4(),
                key="crm",
                endpoint="https://crm.internal/mcp",
                catalog_revision=3,
                definitions=[{"name": "customer.report"}],
            ),
        ),
        source_run_id=run_id or uuid.uuid4(),
        conversation_id=conversation_id,
        entry_channel=entry_channel,
        # 聊天入口的 Run 带着这条消息自己的投递目标（创建会话）：PUSH 的 Draft 必须有它。
        delivery_route=(
            DeliveryRouteInput(
                channel=entry_channel,
                bot_id="bot-1",
                external_user_id="ext-1",
                external_conversation_id="conv-1",
            )
            if entry_channel == "WECOM"
            else None
        ),
        entry_id=uuid.uuid4(),
        input_text=input_text,
        input_message_id=input_message_id,
        draft_action=draft_action,
        locale=locale,
    )


def _registry(
    context: TaskSubmissionContext,
    client: WorkerTaskClient,
    *,
    settings_client: Any = None,
    fallback_timezone: str | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()
    BackgroundTaskToolSet(
        client=client,
        context=context,
        skills=[_skill()],
        session_factory=runtime_session_factory,
        settings_client=settings_client,
        fallback_timezone=fallback_timezone,
    ).register(registry)
    return registry


async def _invoke(
    registry: ToolRegistry, name: str, arguments: dict[str, Any], *, call_id: str | None = None
) -> dict[str, Any]:
    definition = registry.get(name)
    assert definition is not None and definition.handler is not None, f"{name} is not registered"
    call = ToolCall(
        call_id=call_id or f"call-{uuid.uuid4()}",
        name=name,
        arguments=arguments,
    )
    try:
        result = await definition.handler(arguments, call=call)
    except ToolError as exc:
        return cast(dict[str, Any], json.loads(exc.content()))
    return cast(dict[str, Any], json.loads(result.content))


def _internal_headers(tenant: TenantContext, **extra: str) -> dict[str, str]:
    headers = {
        "X-Internal-Service": TOKEN,
        "X-Tenant-Id": tenant.tenant_id,
        "X-Actor-User-Id": str(tenant.platform_user_id),
    }
    headers.update(extra)
    return headers


async def _confirm(tenant: TenantContext, draft: dict[str, Any]) -> dict[str, Any]:
    """模拟 surface 在**用户显式动作**后调用 API-27（Runtime 没有这条通路）。"""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=worker_app), base_url="http://worker"
    ) as http:
        response = await http.post(
            f"/internal/schedule-drafts/{draft['draft_id']}/confirm",
            json={"draft_hash": draft["draft_hash"]},
            headers=_internal_headers(
                tenant,
                **{
                    "X-Confirmation-Surface": "WEBCHAT",
                    "X-Confirmation-Ref": str(uuid.uuid4()),
                    "Idempotency-Key": f"confirm-{uuid.uuid4()}",
                },
            ),
        )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json()["data"])


def _draft_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "instruction": "每天 9 点提醒我开周会",
        "timezone": TZ,
        "recurrence": {"kind": "CRON", "cron": "0 9 * * *"},
        "payload": {"kind": "REMINDER", "text": "开周会"},
        "name": "周会提醒",
    }
    args.update(overrides)
    return args


async def _count(table: str, tenant_id: str) -> int:
    async with worker_session_factory()() as session:
        return int(
            (
                await session.execute(
                    text(f"SELECT count(*) FROM task.{table} WHERE tenant_id = :t"), {"t": tenant_id}
                )
            ).scalar_one()
        )


async def _draft_payloads(tenant_id: str) -> list[dict[str, Any]]:
    async with worker_session_factory()() as session:
        rows = await session.scalars(
            text(
                "SELECT payload_json FROM task.task_schedule_draft "
                "WHERE tenant_id = :t ORDER BY create_time"
            ),
            {"t": tenant_id},
        )
        return [dict(row) for row in rows.all()]


async def _draft_row(tenant_id: str, draft_id: str) -> dict[str, Any]:
    async with worker_session_factory()() as session:
        row = (
            await session.execute(
                text(
                    "SELECT status, kind, preview_json, expires_at, draft_hash FROM task.task_schedule_draft "
                    "WHERE tenant_id = :t AND id = :id"
                ),
                {"t": tenant_id, "id": uuid.UUID(draft_id)},
            )
        ).one()
        return dict(row._mapping)


async def _events(tenant_id: str) -> list[CanonicalEvent]:
    async with runtime_session_factory()() as session:
        rows = await session.scalars(
            sa.select(CanonicalEvent)
            .where(CanonicalEvent.tenant_id == tenant_id)
            .order_by(CanonicalEvent.seq)
        )
        return list(rows.all())


async def _published(tenant: TenantContext, result: dict[str, Any]) -> dict[str, Any]:
    """确认身份从持久预览取，模型回执只包含业务内容。"""
    assert result["preview_publication"] == "PUBLISHED"
    assert not {"draft_id", "draft_hash", "preview_event_seq"} & result.keys()
    return (await _events(tenant.tenant_id))[-1].payload_json


# --------------------------------------------------------------------------------------
# 1. 三种模式都只产 Draft，并在同回合写确认卡片事件
# --------------------------------------------------------------------------------------


async def test_draft_schedule_prompts_model_to_carry_conversation_constraints(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        draft_tool = next(tool for tool in registry.model_tools() if tool.name == DRAFT_SCHEDULE_TOOL)
    finally:
        await client.aclose()

    prompt_schema = draft_tool.input_schema["properties"]["payload"]["properties"]["prompt"]
    description = prompt_schema["description"].lower()
    assert "self-contained" in description
    assert "constraint the user stated in this conversation" in description
    assert "columns" in description


async def test_reminder_draft_has_no_side_effects_and_publishes_one_preview(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        result = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args())
    finally:
        await client.aclose()

    draft = await _draft_row(tenant.tenant_id, (await _published(tenant, result))["draft_id"])
    preview = draft["preview_json"]
    assert draft["status"] == "PENDING"
    assert preview["what"] == "开周会"
    assert TZ in preview["recurrence"]["timezone"]
    assert preview["delivery"] == "NONE", "WebChat 入口不承诺主动推送"
    assert preview["mode"] == "REMINDER"
    assert result["resolved_payload"] == {"text": "开周会"}
    for key in (
        "status",
        "kind",
        "mode",
        "preview",
        "delivery",
        "display",
        "resolved_plan",
        "expires_at",
        "budget_source",
        "session_target",
    ):
        assert key not in result, f"模型回执不得携带 Runtime 预览字段 {key}"
    assert "business requirements" in result["next_step"]
    assert "Never print enum codes" in result["next_step"]

    for table in ("task_schedule", "task_schedule_revision", "schedule_fire", "task_execution"):
        assert await _count(table, tenant.tenant_id) == 0, f"draft must not create {table}"
    assert await _count("task_schedule_draft", tenant.tenant_id) == 1

    rows = await _events(tenant.tenant_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.event_type == "ASSISTANT_MESSAGE"
    assert row.stream_type == "message.completed"
    assert row.run_id is not None
    assert uuid.UUID(row.payload_json["draft_id"])
    assert row.payload_json["draft_hash"] == draft["draft_hash"]
    assert "周会提醒" in row.payload_json["text"]
    assert "回复「确认」" in row.payload_json["text"]
    expires_at = row.payload_json["expires_at"].replace("Z", "+00:00")
    assert datetime.fromisoformat(expires_at) == draft["expires_at"]


async def test_repeated_draft_call_replays_the_same_draft_and_preview(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    """重复工具调用（同参数）不能长出第二条 Draft 或第二张卡。"""
    context = _context(tenant, conversation)
    client = _client()
    try:
        registry = _registry(context, client)
        first = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args())
        second = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args())
    finally:
        await client.aclose()

    assert first == second
    assert await _count("task_schedule_draft", tenant.tenant_id) == 1
    assert len(await _events(tenant.tenant_id)) == 1


async def test_skill_draft_resolves_the_effective_skill(
    tenant: TenantContext, conversation: uuid.UUID, install_worker_boundaries: FakeMaterials
) -> None:
    install_worker_boundaries.result = skill_materials()
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        result = await _invoke(
            registry,
            DRAFT_SCHEDULE_TOOL,
            _draft_args(
                instruction="每天 9 点用周报 Skill 生成简报",
                payload={
                    "kind": "SKILL_PLAN",
                    "skill_key": "weekly-report",
                    "input": {"body": "{{fire_date}} 的客户简报"},
                },
            ),
        )
    finally:
        await client.aclose()

    event = await _published(tenant, result)
    assert (await _draft_row(tenant.tenant_id, event["draft_id"]))["preview_json"]["mode"] == "SKILL"
    payload = (await _draft_payloads(tenant.tenant_id))[0]
    assert payload["payload"]["skill_id"] == str(SKILL_ID)
    assert payload["payload"]["input"] == {"body": "{{fire_date}} 的客户简报"}


async def test_agentic_draft_maps_skill_allowlist_and_keeps_budget(
    tenant: TenantContext, conversation: uuid.UUID, install_worker_boundaries: FakeMaterials
) -> None:
    install_worker_boundaries.result = agentic_materials(
        ScheduleToolMaterials(
            source="SKILL",
            tool_name="weekly-report",
            skill_id=SKILL_ID,
            catalog_revision=3,
        ),
        ScheduleToolMaterials(
            source="MCP", tool_name="customer.report", server_key="crm", catalog_revision=3
        ),
    )
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        result = await _invoke(
            registry,
            DRAFT_SCHEDULE_TOOL,
            _draft_args(
                instruction="每周一 9 点汇总 A 客户数据",
                payload={
                    "kind": "AGENT_TURN",
                    "prompt": "汇总 A 客户上周数据并生成周报",
                    "tools_allow": [
                        "SKILL:weekly-report:weekly-report",
                        "MCP:crm:customer.report",
                    ],
                },
            ),
        )
    finally:
        await client.aclose()

    event = await _published(tenant, result)
    preview = (await _draft_row(tenant.tenant_id, event["draft_id"]))["preview_json"]
    assert preview["mode"] == "AGENTIC"
    assert result["resolved_payload"] == {"prompt": "汇总 A 客户上周数据并生成周报"}
    assert preview["budget"] == {}
    assert preview["budget_source"] == "PLATFORM"
    spec = (await _draft_payloads(tenant.tenant_id))[0]["payload"]
    assert spec["tools_allow"] == [
        f"SKILL:{SKILL_ID}:weekly-report",
        "MCP:crm:customer.report",
    ]


async def test_wecom_entry_requests_push_delivery(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation, entry_channel="WECOM"), client)
        result = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args())
    finally:
        await client.aclose()
    event = await _published(tenant, result)
    preview = (await _draft_row(tenant.tenant_id, event["draft_id"]))["preview_json"]
    assert preview["delivery"] == "PUSH"
    assert preview["destination"]["kind"] == "CURRENT_IM"
    assert "ext-1" not in str(result)
    draft = (await _draft_payloads(tenant.tenant_id))[0]
    # 冻结创建时的目标（会话级），并记下入口只作审计的 source。
    assert draft["delivery"]["route"] == {
        "channel": "WECOM",
        "bot_id": "bot-1",
        "external_user_id": "ext-1",
        "external_conversation_id": "conv-1",
    }
    assert draft["context"]["source"]["origin_channel"] == "WECOM"


async def test_current_session_draft_freezes_the_creator_conversation(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        await _invoke(
            registry,
            DRAFT_SCHEDULE_TOOL,
            _draft_args(
                session_target="current",
                payload={"kind": "REMINDER", "text": "开周会"},
            ),
        )
    finally:
        await client.aclose()

    draft = (await _draft_payloads(tenant.tenant_id))[0]
    # current 的会话身份只来自可信 Run 上下文，模型/用户不能自报。
    assert draft["context"]["session_conversation_id"] == str(conversation)


class _OwnerTargets:
    async def list_targets(self, *, tenant_id, platform_user_id, agent_id):
        del tenant_id, platform_user_id, agent_id
        return (
            DeliveryRouteInput(
                channel="WECOM",
                bot_id="bot-1",
                external_user_id="ext-1",
                external_conversation_id="conv-1",
            ),
        )


async def test_web_entry_can_push_to_an_explicit_owner_target(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    route = {
        "channel": "WECOM",
        "bot_id": "bot-1",
        "external_user_id": "ext-1",
        "external_conversation_id": "conv-1",
    }
    worker_app.state.channel_targets_client = _OwnerTargets()
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        targets = await _invoke(registry, LIST_DELIVERY_TARGETS_TOOL, {})
        label = targets["targets"][0]["label"]
        result = await _invoke(
            registry,
            DRAFT_SCHEDULE_TOOL,
            _draft_args(delivery={"intent": "PUSH", "target": label}),
        )
    finally:
        await client.aclose()
        del worker_app.state.channel_targets_client

    assert "ext-1" not in str(targets) and "conv-1" not in str(targets)
    assert label == delivery_target_key(DeliveryRouteInput.model_validate(route))
    assert targets["targets"] == [
        {"label": label, "display": "你的企业微信", "channel": "WECOM"}
    ]
    assert (
        await _draft_row(tenant.tenant_id, (await _published(tenant, result))["draft_id"])
    )["preview_json"]["delivery"] == "PUSH"
    draft = (await _draft_payloads(tenant.tenant_id))[0]
    assert draft["delivery"]["route"] == route


async def test_chat_entry_leaves_confirmation_to_runtime(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation, entry_channel="WECOM"), client)
        result = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args())
    finally:
        await client.aclose()

    assert "confirm_command" not in result
    assert "business requirements" in result["next_step"]
    assert "确认" not in result["next_step"] and "拒绝" not in result["next_step"]
    assert "/confirm" not in result["next_step"]


# --------------------------------------------------------------------------------------
# 2. 澄清：时区缺失/非法、复合指令必须拆分
# --------------------------------------------------------------------------------------


async def test_draft_uses_current_platform_default_timezone(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(
            _context(tenant, conversation),
            client,
            settings_client=_DefaultTimezoneClient("America/New_York"),
        )
        result = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(timezone=None))
    finally:
        await client.aclose()

    assert "error" not in result, result
    event = await _published(tenant, result)
    preview = (await _draft_row(tenant.tenant_id, event["draft_id"]))["preview_json"]
    assert "America/New_York" in preview["recurrence"]["timezone"]
    assert await _count("task_schedule_draft", tenant.tenant_id) == 1


async def test_explicit_timezone_wins_without_reading_settings(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(
            _context(tenant, conversation),
            client,
            # If the tool reads settings despite an explicit timezone, this raises.
            settings_client=_FailingSettingsClient(),
        )
        result = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(timezone="Asia/Tokyo"))
    finally:
        await client.aclose()

    assert "error" not in result, result
    event = await _published(tenant, result)
    preview = (await _draft_row(tenant.tenant_id, event["draft_id"]))["preview_json"]
    assert "Asia/Tokyo" in preview["recurrence"]["timezone"]


async def test_settings_unavailable_fails_without_creating_a_draft(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(
            _context(tenant, conversation),
            client,
            settings_client=_FailingSettingsClient(),
        )
        result = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(timezone=None))
    finally:
        await client.aclose()

    assert result["error"]["code"] == "PLATFORM_SETTINGS_UNAVAILABLE"
    assert await _count("task_schedule_draft", tenant.tenant_id) == 0
    assert await _events(tenant.tenant_id) == []


async def test_missing_timezone_asks_the_user_instead_of_defaulting(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        missing = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(timezone=None))
        invalid = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(timezone="Mars/Olympus"))
    finally:
        await client.aclose()

    assert missing["error"]["code"] == "SCHEDULE_TIMEZONE_REQUIRED"
    assert "ask the user" in missing["error"]["message"]
    assert invalid["error"]["code"] == "SCHEDULE_DRAFT_INVALID"
    assert invalid["error"]["retryable"] is True
    assert invalid["error"]["detail"]["reason"] == "INVALID_TIMEZONE"
    assert await _count("task_schedule_draft", tenant.tenant_id) == 0
    assert await _events(tenant.tenant_id) == []


async def test_multi_customer_parameters_must_be_split_into_separate_drafts(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        result = await _invoke(
            registry,
            DRAFT_SCHEDULE_TOOL,
            _draft_args(context={"parameters": {"customer": ["A", "B", "C"]}}),
        )
    finally:
        await client.aclose()

    assert result["error"]["code"] == "SCHEDULE_DRAFT_INVALID"
    assert result["error"]["retryable"] is True
    assert result["error"]["detail"] == {"reason": "MULTIPLE_TARGETS", "fields": ["customer"]}
    assert "one schedule" in result["error"]["message"]
    assert await _count("task_schedule_draft", tenant.tenant_id) == 0


# --------------------------------------------------------------------------------------
# 3. 模型面没有 create/confirm；同轮自确认在协议层被拒绝（E-14）
# --------------------------------------------------------------------------------------


async def _create_draft(
    tenant: TenantContext,
    conversation: uuid.UUID,
    *,
    run_id: uuid.UUID | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation, run_id=run_id), client)
        draft = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(**overrides))
    finally:
        await client.aclose()
    assert "error" not in draft, draft
    return await _published(tenant, draft)


def _authorization(
    action: str,
    draft: dict[str, Any],
    *,
    message_id: str,
    draft_hash: str | None = None,
) -> DraftActionAuthorization:
    return DraftActionAuthorization(
        action=action,  # type: ignore[arg-type]
        draft_id=uuid.UUID(draft["draft_id"]),
        draft_hash=draft_hash or str(draft["draft_hash"]),
        confirmation_ref=message_id,
        preview_seq=1,
    )


def _action_context(
    tenant: TenantContext,
    conversation: uuid.UUID,
    *,
    text: str,
    message_id: str,
    draft: dict[str, Any] | None = None,
    draft_hash: str | None = None,
    action: str | None = None,
    locale: str = "zh-CN",
) -> TaskSubmissionContext:
    intent = action or ("CONFIRM" if text == "确认" else "REJECT")
    authorization = (
        _authorization(intent, draft, message_id=message_id, draft_hash=draft_hash)
        if draft is not None
        else None
    )
    return _context(
        tenant,
        conversation,
        run_id=uuid.uuid4(),
        input_text=text,
        input_message_id=message_id,
        draft_action=authorization,
        locale=locale,
    )


async def _draft_status(tenant_id: str, draft_id: str) -> str | None:
    async with worker_session_factory()() as session:
        return await session.scalar(
            text("SELECT status FROM task.task_schedule_draft WHERE tenant_id = :t AND id = :id"),
            {"t": tenant_id, "id": uuid.UUID(draft_id)},
        )


async def _invoke_action(
    tenant: TenantContext,
    conversation: uuid.UUID,
    *,
    text: str,
    message_id: str,
    draft: dict[str, Any] | None = None,
    draft_hash: str | None = None,
) -> dict[str, Any]:
    client = _client()
    try:
        registry = _registry(
            _action_context(
                tenant,
                conversation,
                text=text,
                message_id=message_id,
                draft=draft,
                draft_hash=draft_hash,
            ),
            client,
        )
        tool = CONFIRM_SCHEDULE_DRAFT_TOOL if text == "确认" else REJECT_SCHEDULE_DRAFT_TOOL
        return await _invoke(registry, tool, {})
    finally:
        await client.aclose()


def _dummy_draft() -> dict[str, Any]:
    return {"draft_id": str(uuid.uuid4()), "draft_hash": "sha256:" + "d" * 64}


async def test_schedule_tools_preserve_read_keys_and_serial_actions(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
    finally:
        await client.aclose()

    listing = registry.get(LIST_SCHEDULES_TOOL)
    detail = registry.get(GET_SCHEDULE_TOOL)
    assert listing.concurrency == detail.concurrency == ToolConcurrency.PARALLEL_READ
    assert listing.resource_key and listing.resource_key({"page": 2}) == "schedules:list"
    assert detail.resource_key and detail.resource_key({"schedule_id": "abc"}) == "schedule:abc"
    assert detail.resource_key({"query": "周报"}) is None
    targets = registry.get(LIST_DELIVERY_TARGETS_TOOL)
    assert targets.effect == ToolEffect.READ
    assert targets.concurrency == ToolConcurrency.SERIAL
    for name in (DRAFT_SCHEDULE_UPDATE_TOOL, CANCEL_TASK_TOOL, ANSWER_TASK_TOOL):
        action = registry.get(name)
        assert action.effect == ToolEffect.WRITE
        assert action.concurrency == ToolConcurrency.SERIAL
        assert action.resource_key is None
        assert action.write_targets and action.write_targets({}) == {"task"}


async def test_confirm_and_reject_tools_exist_only_for_the_matching_intent(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    dummy = _dummy_draft()
    try:
        plain = {
            tool.name for tool in _registry(_context(tenant, conversation), client).model_tools()
        }
        confirming = {
            tool.name
            for tool in _registry(
                _action_context(
                    tenant, conversation, text="确认", message_id="msg-confirm", draft=dummy
                ),
                client,
            ).model_tools()
        }
        rejecting = {
            tool.name
            for tool in _registry(
                _action_context(
                    tenant, conversation, text="拒绝", message_id="msg-reject", draft=dummy
                ),
                client,
            ).model_tools()
        }
    finally:
        await client.aclose()

    assert DRAFT_SCHEDULE_TOOL in plain and DRAFT_SCHEDULE_UPDATE_TOOL in plain
    assert CONFIRM_SCHEDULE_DRAFT_TOOL not in plain
    assert REJECT_SCHEDULE_DRAFT_TOOL not in plain
    assert CONFIRM_SCHEDULE_DRAFT_TOOL in confirming
    assert REJECT_SCHEDULE_DRAFT_TOOL not in confirming
    assert REJECT_SCHEDULE_DRAFT_TOOL in rejecting
    assert CONFIRM_SCHEDULE_DRAFT_TOOL not in rejecting
    assert hasattr(WorkerTaskClient, "confirm_schedule_draft")
    assert hasattr(WorkerTaskClient, "reject_schedule_draft")


async def test_preview_without_admission_binding_cannot_be_confirmed(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    run_id = uuid.uuid4()
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation, run_id=run_id), client)
        draft = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args())
        names = {tool.name for tool in registry.model_tools()}
    finally:
        await client.aclose()

    draft = await _published(tenant, draft)
    assert CONFIRM_SCHEDULE_DRAFT_TOOL not in names
    assert REJECT_SCHEDULE_DRAFT_TOOL not in names
    assert await _count("task_schedule", tenant.tenant_id) == 0
    assert await _draft_status(tenant.tenant_id, draft["draft_id"]) == "PENDING"

    # 协议层仍然拒绝没有用户动作来源的直接确认（模型工具上下文没有这条通路）。
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=worker_app), base_url="http://worker"
    ) as http:
        response = await http.post(
            f"/internal/schedule-drafts/{draft['draft_id']}/confirm",
            json={"draft_hash": draft["draft_hash"]},
            headers=_internal_headers(tenant, **{"Idempotency-Key": f"self-{uuid.uuid4()}"}),
        )
    assert response.status_code == 409
    assert response.json()["code"] == "SCHEDULE_CONFIRMATION_REQUIRED"


class _DraftProvider:
    def __init__(self, *, preview: bool) -> None:
        self.preview = preview
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if not self.preview or self.calls != 1:
            raise AssertionError("unexpected model decision after a bound action or published preview")
        return ModelResponse(
            content="", finish_reason="tool_calls",
            tool_calls=(ModelToolCall(id="draft-1", name=DRAFT_SCHEDULE_TOOL, arguments=_draft_args()),),
        )


async def _execute_draft(context: TaskSubmissionContext, provider: _DraftProvider) -> list[ExecutorEvent]:
    async def not_cancelled() -> bool:
        return False

    request = ExecutorRequest(
        agent=context.agent, model=context.model, input_text=context.input_text,
        input_message_id=context.input_message_id, draft_action=context.draft_action,
        is_cancel_requested=not_cancelled,
    )
    client = _client()
    try:
        registry = ToolRegistry()
        BackgroundTaskToolSet(
            client=client, context=context, skills=context.skills,
            session_factory=runtime_session_factory, draft_reply=request.draft_reply,
        ).register(registry)
        runner = AgentRunner(provider=provider, registry=registry)
        executor = AgentRunnerExecutor(runner=runner, request=request)
        return [event async for event in executor.run()]
    finally:
        await client.aclose()


@pytest.mark.parametrize(("word", "expected"), [("确认", "CONFIRMED"), ("拒绝", "REJECTED")])
async def test_bound_action_executes_once_without_model(
    tenant: TenantContext, conversation: uuid.UUID, word: str, expected: str
) -> None:
    draft = await _create_draft(tenant, conversation)
    context = _action_context(
        tenant, conversation, text=word, message_id=f"msg-{uuid.uuid4()}", draft=draft
    )
    provider = _DraftProvider(preview=False)
    events = await _execute_draft(context, provider)
    assert provider.calls == 0
    assert [event.type for event in events].count("tool.completed") == 1
    assert events[-1].type == "runner.outcome"
    assert events[-1].data["status"] == "COMPLETED"
    assert events[-1].data["receipt_text"]
    assert await _draft_status(tenant.tenant_id, draft["draft_id"]) == expected
    assert await _count("task_schedule", tenant.tenant_id) == int(expected == "CONFIRMED")


async def test_published_preview_ends_turn_without_model_summary(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    provider = _DraftProvider(preview=True)
    context = _context(tenant, conversation, input_text="每天 9 点提醒我开周会", input_message_id="msg-1")
    events = await _execute_draft(context, provider)
    assert provider.calls == 1
    assert events[-1].data["preview_published"] is True
    assert events[-1].data["final_text"] == ""
    assert len([row for row in await _events(tenant.tenant_id) if row.payload_json.get("draft_id")]) == 1


async def test_confirm_applies_the_bound_preview(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    draft = await _create_draft(tenant, conversation)

    receipt = await _invoke_action(
        tenant, conversation, text="确认", message_id=f"msg-{uuid.uuid4()}", draft=draft
    )

    assert receipt["status"] == "CONFIRMED"
    assert not {"schedule_id", "draft_id", "schedule_status"} & receipt.keys()
    assert receipt["display"]["status"] == "启用中"
    assert "schedule ID" in receipt["next_step"]
    next_fire = datetime.fromisoformat(receipt["next_fire_at"]).astimezone(ZoneInfo(TZ))
    assert f"{next_fire.strftime('%Y-%m-%d %H:%M')} ({TZ})" in receipt["message"]
    assert await _count("task_schedule", tenant.tenant_id) == 1
    assert await _draft_status(tenant.tenant_id, draft["draft_id"]) == "CONFIRMED"


@pytest.mark.parametrize(
    ("locale", "word", "expected"),
    [
        ("zh-CN", "确认", "这份定时任务预览已被拒绝，无法再确认。如有需要，我可以重新生成预览。"),
        ("en-US", "confirm", "This scheduled task preview was rejected and can no longer be confirmed. "
         "I can generate a new preview if you want."),
    ],
)
async def test_reject_invalidates_the_bound_preview_immediately(
    tenant: TenantContext, conversation: uuid.UUID, locale: str, word: str, expected: str,
) -> None:
    draft = await _create_draft(tenant, conversation)

    rejected = await _invoke_action(
        tenant, conversation, text="拒绝", message_id=f"msg-{uuid.uuid4()}", draft=draft
    )

    assert rejected["status"] == "REJECTED"
    assert rejected["message"]
    assert rejected["display"]["status"] == "已拒绝"
    assert "draft ID" in rejected["next_step"]
    assert "draft_id" not in rejected
    assert await _draft_status(tenant.tenant_id, draft["draft_id"]) == "REJECTED"
    assert await _count("task_schedule", tenant.tenant_id) == 0

    # 拒绝之后再说“确认”：绑定仍在，但 Draft 已拒绝，显式返回且不回退、不创建任务。
    context = _action_context(
        tenant, conversation, text=word, message_id=f"msg-{uuid.uuid4()}", draft=draft,
        action="CONFIRM", locale=locale,
    )
    provider = _DraftProvider(preview=False)
    events = await _execute_draft(context, provider)
    assert provider.calls == 0
    assert events[-1].data["receipt_text"] == expected
    assert await _draft_status(tenant.tenant_id, draft["draft_id"]) == "REJECTED"
    assert await _count("task_schedule", tenant.tenant_id) == 0


async def test_rejecting_an_already_rejected_preview_states_the_fact_only(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    draft = await _create_draft(tenant, conversation)
    await _invoke_action(
        tenant, conversation, text="拒绝", message_id=f"msg-{uuid.uuid4()}", draft=draft
    )

    outcome = await _invoke_action(
        tenant, conversation, text="拒绝", message_id=f"msg-{uuid.uuid4()}", draft=draft
    )

    assert outcome["status"] == "REJECTED"
    assert "draft_schedule" not in outcome["message"]
    assert await _count("task_schedule", tenant.tenant_id) == 0


async def test_bound_target_wins_over_a_newer_preview(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    first = await _create_draft(
        tenant,
        conversation,
        run_id=uuid.uuid4(),
        instruction="每天 9 点提醒我开会",
        name="提醒A",
        payload={"kind": "REMINDER", "text": "开会"},
    )
    latest = await _create_draft(
        tenant,
        conversation,
        run_id=uuid.uuid4(),
        instruction="每天 10 点提醒我喝水",
        name="提醒B",
        payload={"kind": "REMINDER", "text": "喝水"},
        recurrence={"kind": "CRON", "cron": "0 10 * * *"},
    )

    receipt = await _invoke_action(
        tenant, conversation, text="确认", message_id=f"msg-{uuid.uuid4()}", draft=first
    )

    assert receipt["status"] == "CONFIRMED"
    assert await _draft_status(tenant.tenant_id, first["draft_id"]) == "CONFIRMED"
    assert await _draft_status(tenant.tenant_id, latest["draft_id"]) == "PENDING"


async def test_stale_draft_hash_is_rejected_without_side_effects(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    draft = await _create_draft(tenant, conversation)

    outcome = await _invoke_action(
        tenant,
        conversation,
        text="确认",
        message_id=f"msg-{uuid.uuid4()}",
        draft=draft,
        draft_hash="sha256:" + "e" * 64,
    )

    assert outcome["status"] == "STALE"
    assert outcome["message"]
    assert await _count("task_schedule", tenant.tenant_id) == 0
    assert await _draft_status(tenant.tenant_id, draft["draft_id"]) == "PENDING"


async def test_confirm_tool_requires_an_admitted_preview(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    client = _client()
    try:
        registry = _registry(
            _action_context(
                tenant, conversation, text="确认", message_id=f"msg-{uuid.uuid4()}"
            ),
            client,
        )
        names = {tool.name for tool in registry.model_tools()}
    finally:
        await client.aclose()

    assert CONFIRM_SCHEDULE_DRAFT_TOOL not in names
    assert await _count("task_schedule", tenant.tenant_id) == 0


# --------------------------------------------------------------------------------------
# 4. 生命周期：多匹配澄清、UPDATE 差异、终态只能新建、重试幂等身份
# --------------------------------------------------------------------------------------


async def _create_schedule(
    tenant: TenantContext, conversation: uuid.UUID, *, name: str, cron: str = "0 9 * * *"
) -> dict[str, Any]:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        draft = await _invoke(
            registry, DRAFT_SCHEDULE_TOOL, _draft_args(name=name, recurrence={"kind": "CRON", "cron": cron})
        )
    finally:
        await client.aclose()
    assert "error" not in draft, draft
    draft = await _published(tenant, draft)
    return {**await _confirm(tenant, draft), "draft": draft, "name": name, "cron": cron}


async def test_ambiguous_target_returns_candidates_instead_of_guessing(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    first = await _create_schedule(tenant, conversation, name="天气任务")
    second = await _create_schedule(tenant, conversation, name="天气任务-备份")
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        ambiguous = await _invoke(registry, PAUSE_SCHEDULE_TOOL, {"query": "天气任务"})
        missing = await _invoke(registry, PAUSE_SCHEDULE_TOOL, {"query": "不存在的任务"})
        exact = await _invoke(registry, PAUSE_SCHEDULE_TOOL, {"schedule_id": first["schedule_id"]})
    finally:
        await client.aclose()

    assert ambiguous["error"]["code"] == "SCHEDULE_AMBIGUOUS"
    candidate_ids = {item["schedule_id"] for item in ambiguous["error"]["detail"]["candidates"]}
    assert candidate_ids == {first["schedule_id"], second["schedule_id"]}
    assert missing["error"]["code"] == "SCHEDULE_NOT_FOUND"
    assert exact["status"] == "PAUSED"


async def test_delete_schedule_tool_accepts_any_status(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    created = await _create_schedule(tenant, conversation, name="待删除任务")
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        deleted = await _invoke(
            registry,
            DELETE_SCHEDULE_TOOL,
            {"schedule_id": created["schedule_id"]},
        )
    finally:
        await client.aclose()

    assert deleted == {"schedule_id": created["schedule_id"], "deleted": True}
    async with worker_session_factory()() as session:
        is_deleted = await session.scalar(
            text("SELECT is_deleted FROM task.task_schedule WHERE id = :id"),
            {"id": created["schedule_id"]},
        )
    assert is_deleted is True


async def test_update_draft_shows_the_diff_and_binds_the_config_version(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    created = await _create_schedule(tenant, conversation, name="周会提醒", cron="0 9 * * *")
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        draft = await _invoke(
            registry,
            DRAFT_SCHEDULE_UPDATE_TOOL,
            _draft_args(
                schedule_id=created["schedule_id"],
                recurrence={"kind": "CRON", "cron": "30 8 * * *"},
            ),
        )
    finally:
        await client.aclose()

    preview_event = await _published(tenant, draft)
    draft_row = await _draft_row(tenant.tenant_id, preview_event["draft_id"])
    assert draft_row["kind"] == "UPDATE"
    diff = {item["field"]: item for item in draft_row["preview_json"]["diff"]}
    assert diff["recurrence"]["before"]["cron"] == "0 9 * * *"
    assert diff["recurrence"]["after"]["cron"] == "30 8 * * *"
    payload = (await _draft_payloads(tenant.tenant_id))[-1]
    assert payload["kind"] == "UPDATE"
    assert payload["base_schedule_id"] == created["schedule_id"]
    assert payload["base_config_version"] == created["config_version"]


async def test_ended_or_cancelled_schedule_can_only_be_recreated(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    created = await _create_schedule(tenant, conversation, name="一次性提醒")
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        cancelled = await _invoke(
            registry, "cancel_schedule", {"schedule_id": created["schedule_id"]}
        )
        update = await _invoke(
            registry,
            DRAFT_SCHEDULE_UPDATE_TOOL,
            _draft_args(schedule_id=created["schedule_id"]),
        )
        resume = await _invoke(registry, RESUME_SCHEDULE_TOOL, {"schedule_id": created["schedule_id"]})
    finally:
        await client.aclose()

    assert cancelled["status"] == "CANCELLED"
    assert update["error"]["code"] == "SCHEDULE_STATE_INVALID"
    assert update["error"]["detail"]["repair"] == "CREATE_NEW"
    assert resume["error"]["code"] == "SCHEDULE_STATE_INVALID"
    assert await _count("task_schedule_draft", tenant.tenant_id) == 1, "终态目标不产生新 Draft"


async def test_lifecycle_retry_reuses_one_idempotent_command(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    created = await _create_schedule(tenant, conversation, name="每 2 小时巡检")
    context = _context(tenant, conversation)
    client = _client()
    try:
        registry = _registry(context, client)
        arguments = {"schedule_id": created["schedule_id"], "reason": "USER_REQUEST"}
        first = await _invoke(registry, "cancel_schedule", arguments, call_id="call-fixed")
        retry = await _invoke(registry, "cancel_schedule", arguments, call_id="call-fixed")
        other = await _invoke(registry, "cancel_schedule", arguments, call_id="call-other")
    finally:
        await client.aclose()

    assert first["status"] == "CANCELLED"
    assert retry == first, "同一次工具调用的重试必须重放首次结果"
    assert other["status"] == "CANCELLED", "服务本身对重复 cancel 幂等"
    # 服务对重复 cancel 本身是幂等的，因此「换一条命令」的判据是提交台账的身份数，
    # 而不是第二次调用的返回值：3 次请求只应占 2 个幂等身份。
    async with worker_session_factory()() as session:
        identities = int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM task.task_submission "
                        "WHERE tenant_id = :t AND endpoint = 'schedule-actions'"
                    ),
                    {"t": tenant.tenant_id},
                )
            ).scalar_one()
        )
    assert identities == 2


async def test_update_preserves_workday_only_when_omitted(
    tenant: TenantContext, conversation: uuid.UUID
) -> None:
    """UPDATE 未提供 workday_only 时保留 base Revision 的策略，不静默关闭工作日。"""
    created = await _create_schedule(tenant, conversation, name="工作日提醒", cron="0 9 * * *")
    async with worker_session_factory()() as session, session.begin():
        revision_id = await session.scalar(
            text(
                "SELECT current_revision_id FROM task.task_schedule "
                "WHERE id = :id AND tenant_id = :t"
            ),
            {"id": uuid.UUID(created["schedule_id"]), "t": tenant.tenant_id},
        )
        await session.execute(
            text(
                "UPDATE task.task_schedule_revision "
                "SET schedule_policy = :policy WHERE id = :id"
            ),
            {
                "id": revision_id,
                "policy": '{"workday_only": true, "concurrency_policy": "SKIP_IF_RUNNING", '
                '"max_concurrency": 1, "dst_gap_policy": "SKIP", '
                '"dst_fold_policy": "FIRST"}',
            },
        )

    client = _client()
    try:
        registry = _registry(_context(tenant, conversation), client)
        draft = await _invoke(
            registry,
            DRAFT_SCHEDULE_UPDATE_TOOL,
            _draft_args(schedule_id=created["schedule_id"], name="工作日提醒（改名）"),
        )
    finally:
        await client.aclose()

    preview_event = await _published(tenant, draft)
    draft_row = await _draft_row(tenant.tenant_id, preview_event["draft_id"])
    assert draft_row["kind"] == "UPDATE"
    preview = draft_row["preview_json"]
    assert preview["policy"]["workday_only"] is True
    assert "policy" not in {item["field"] for item in preview["diff"]}
    payload = (await _draft_payloads(tenant.tenant_id))[-1]
    assert payload["policy"]["workday_only"] is True


async def test_wecom_update_does_not_reenable_push(tenant: TenantContext, conversation: uuid.UUID) -> None:
    client = _client()
    try:
        registry = _registry(_context(tenant, conversation, entry_channel="WECOM"), client)
        draft = await _invoke(registry, DRAFT_SCHEDULE_TOOL, _draft_args(
            delivery={"intent": "NONE"}, recurrence={"kind": "CRON", "cron": "0 9 * * *"},
        ))
        created = await _confirm(tenant, await _published(tenant, draft))
        update = await _invoke(registry, DRAFT_SCHEDULE_UPDATE_TOOL, _draft_args(
            schedule_id=created["schedule_id"], recurrence={"kind": "CRON", "cron": "0 10 * * *"},
        ))
        event = await _published(tenant, update)
        preview = (await _draft_row(tenant.tenant_id, event["draft_id"]))["preview_json"]
        assert preview["delivery"] == "NONE"
        assert "resolved_plan" not in update
        assert "preview" not in update
    finally:
        await client.aclose()
