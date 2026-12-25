"""Authoring compiler: validate one model proposal before any Draft exists.

The model may describe the business intent only; this compiler derives the payload kind,
checks it against the already-resolved Run materials and returns either a
`SchedulePlan`, one business question, or structured field errors. It never resolves
materials itself (Worker admission owns that) and never silently downgrades a plan.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from muad_agent_runtime.application.schedule_authoring import (
    DeliveryTargetOption,
    ScheduleAuthoringContext,
    ScheduleAuthoringError,
    compile_schedule_plan,
)
from muad_contracts import (
    AgentTurnPayload,
    DeliveryRouteInput,
    ReminderPayload,
    ResolvedMcpServer,
    ResolvedSkill,
    SkillExecutionMode,
    SkillPlanPayload,
    SkillSource,
)
from muad_skill_sdk.skill_package import SkillPackage

pytestmark = pytest.mark.unit

SKILL_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
TZ = "Asia/Shanghai"


def _skill(*, key: str = "daily-report", frontmatter: dict[str, Any] | None = None) -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=SKILL_ID,
        artifact_id=uuid.uuid4(),
        key=key,
        name="值守日报",
        description="Render the daily duty report",
        version="1.0.0",
        checksum="sha256:" + "c" * 64,
        storage_key="skills/daily-report.tar.gz",
        execution_mode=SkillExecutionMode.SYNC,
        frontmatter=frontmatter or {},
        source=SkillSource.ADMIN,
        risk_level="normal",
    )


def _contract(
    *, invocation: str = "argv", required: tuple[str, ...] = ("company-id",)
) -> dict[str, Any]:
    properties = (
        {"company-id": {"type": "string"}, "no-wecom-push": {"type": "boolean"}}
        if invocation == "argv"
        else {"company_id": {"type": "string"}}
    )
    return {
        "invocation_contract": {
            "version": 1,
            "invocation": invocation,
            "schema": {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
        }
    }


def _mcp() -> ResolvedMcpServer:
    return ResolvedMcpServer(
        mcp_server_id=uuid.uuid4(),
        key="crm",
        endpoint="https://crm.internal/mcp",
        catalog_revision=3,
        definitions=[{"name": "customer.report", "input_schema": {}}],
    )


def _context(
    *, skills: tuple[ResolvedSkill, ...] = (), entry_channel: str | None = "WEBCHAT", **extra: Any
) -> ScheduleAuthoringContext:
    return ScheduleAuthoringContext(
        skills={skill.key: skill for skill in skills},
        mcp_servers=(_mcp(),),
        entry_channel=entry_channel,
        **extra,
    )


def _args(payload: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "instruction": "每天 9 点给客户 22921947 出昨天的值守日报",
        "timezone": TZ,
        "recurrence": {"kind": "CRON", "cron": "0 9 * * *"},
        "payload": payload,
    }
    args.update(overrides)
    return args


def _fields(exc: ScheduleAuthoringError) -> list[dict[str, Any]]:
    return list(exc.data["fields"])


class TestKindDerivation:
    def test_reminder_is_a_fixed_notification_without_tools(self) -> None:
        result = compile_schedule_plan(
            _args({"text": "9 点开周会"}), context=_context()
        )
        assert isinstance(result.plan.payload, ReminderPayload)
        assert result.plan.derived_mode.value == "REMINDER"
        assert result.budget_source == "NONE"
        assert result.tools_allow == []

    def test_daily_report_is_a_fixed_skill_plan(self) -> None:
        result = compile_schedule_plan(
            _args(
                {
                    "skill_key": "daily-report",
                    "input": {"company_id": "22921947"},
                    "argv": ["--company-id", "22921947", "--date", "{{previous_day}}"],
                    "window": {"kind": "DAY", "offset": -1},
                }
            ),
            context=_context(skills=(_skill(),)),
        )
        payload = result.plan.payload
        assert isinstance(payload, SkillPlanPayload)
        assert payload.skill_id == SKILL_ID
        assert payload.input == {"company_id": "22921947"}
        assert payload.argv[-1] == "{{previous_day}}"
        assert result.budget_source == "NONE"

    def test_open_ended_summary_is_an_agent_turn(self) -> None:
        result = compile_schedule_plan(
            _args(
                {
                    "prompt": "汇总 {{previous_day}} 的定时任务执行并指出阻塞项",
                    "tools_allow": ["PLATFORM:list_tasks", f"SKILL:{SKILL_ID}:report.render"],
                }
            ),
            context=_context(skills=(_skill(),)),
        )
        payload = result.plan.payload
        assert isinstance(payload, AgentTurnPayload)
        assert payload.tools_allow == [
            "PLATFORM:list_tasks",
            f"SKILL:{SKILL_ID}:report.render",
        ]
        assert result.budget_source == "PLATFORM"

    def test_kind_is_derived_from_the_fields_not_a_mode_choice(self) -> None:
        result = compile_schedule_plan(
            _args({"skill_key": "daily-report"}), context=_context(skills=(_skill(),))
        )
        assert isinstance(result.plan.payload, SkillPlanPayload)
        assert result.plan.payload.kind == "SKILL_PLAN"

    def test_unknown_kind_is_rejected(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"kind": "SKILL", "text": "x"}), context=_context()
            )
        assert caught.value.code == "SCHEDULE_DRAFT_INVALID"
        assert _fields(caught.value)[0]["field"] == "payload.kind"
        assert "REMINDER" in _fields(caught.value)[0]["allowed_values"]

    def test_conflicting_payload_families_are_rejected(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "text": "提醒"}), context=_context()
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "payload.kind"
        assert error["reason"] == "KIND_CONFLICT"


class TestObviousPayloadErrors:
    @pytest.mark.parametrize(
        ("payload", "field", "reason", "code"),
        [
            ({"kind": "AGENT_TURN"}, "payload.prompt", "MISSING", "SCHEDULE_PARAMETER_INCOMPLETE"),
            ({"kind": "SKILL_PLAN"}, "payload.skill_key", "MISSING", "SCHEDULE_PARAMETER_INCOMPLETE"),
            ({"kind": "REMINDER"}, "payload.text", "MISSING", "SCHEDULE_PARAMETER_INCOMPLETE"),
            (
                {"kind": "REMINDER", "prompt": "x"},
                "payload.prompt",
                "FIELD_NOT_ALLOWED",
                "SCHEDULE_PARAMETER_INCOMPLETE",
            ),
        ],
    )
    def test_wrong_payload_returns_a_structured_field_error(
        self, payload: dict[str, Any], field: str, reason: str, code: str
    ) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(_args(payload), context=_context(skills=(_skill(),)))
        assert caught.value.code == code
        assert _fields(caught.value)[0]["field"] == field
        assert _fields(caught.value)[0]["reason"] == reason
        assert _fields(caught.value)[0]["repair"]


class TestSkillContract:
    def test_unknown_skill_lists_effective_skills(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "missing"}), context=_context(skills=(_skill(),))
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "payload.skill_key"
        assert error["reason"] == "SKILL_NOT_EFFECTIVE"
        assert error["allowed_values"] == ["daily-report"]

    def test_declared_entrypoint_must_be_inside_the_package(self) -> None:
        skill = _skill(frontmatter={"entrypoint": "../escape.py"})
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report"}), context=_context(skills=(skill,))
            )
        error = _fields(caught.value)[0]
        assert error["reason"] == "ENTRYPOINT_INVALID"
        assert error["repair"] == "REIMPORT_SKILL"

    def test_invalid_contract_is_a_platform_failure_not_user_input(self) -> None:
        skill = _skill(
            frontmatter={
                "invocation_contract": {
                    "version": 1,
                    "invocation": "stdin",
                    "schema": {
                        "type": "object",
                        "properties": {},
                        "required": [],
                        "additionalProperties": True,
                    },
                }
            }
        )
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report"}), context=_context(skills=(skill,))
            )
        assert caught.value.code == "SCHEDULE_INVOCATION_CONTRACT_MISSING"
        error = _fields(caught.value)[0]
        assert error["field"] == "payload.skill_key"
        assert error["reason"] == "CONTRACT_INVALID"
        assert error["repair"] == "REIMPORT_SKILL"


    def test_missing_entrypoint_falls_back_to_the_package_default(self) -> None:
        result = compile_schedule_plan(
            _args({"skill_key": "daily-report"}), context=_context(skills=(_skill(),))
        )
        assert isinstance(result.plan.payload, SkillPlanPayload)

    def test_input_cannot_carry_envelope_control_fields(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report", "input": {"company_id": "1", "argv": []}}),
                context=_context(skills=(_skill(),)),
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "payload.input.argv"
        assert error["reason"] == "CONTROL_FIELD_IN_INPUT"

    def test_unknown_window_variable_is_rejected_with_the_allowlist(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args(
                    {
                        "skill_key": "daily-report",
                        "input": {"day": "{{yesterday}}"},
                        "argv": ["--date", "{{previous_day}}"],
                    }
                ),
                context=_context(skills=(_skill(),)),
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "payload.input"
        assert error["reason"] == "UNKNOWN_WINDOW_VARIABLE"
        assert error["allowed_values"] == [
            "fire_date",
            "fire_time",
            "previous_day",
            "previous_workday",
        ]

    def test_argv_must_be_an_array_of_strings(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report", "argv": ["ok", 3]}),
                context=_context(skills=(_skill(),)),
            )
        assert _fields(caught.value)[0]["field"] == "payload.argv"

    def test_argv_contract_accepts_declared_args(self) -> None:
        skill = _skill(frontmatter=_contract())

        result = compile_schedule_plan(
            _args(
                {
                    "skill_key": "daily-report",
                    "argv": ["--company-id", "22921947", "--no-wecom-push"],
                }
            ),
            context=_context(skills=(skill,)),
        )

        assert isinstance(result.plan.payload, SkillPlanPayload)

    def test_argv_contract_rejects_input_only(self) -> None:
        skill = _skill(frontmatter=_contract())

        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report", "input": {"company_id": "1"}}),
                context=_context(skills=(skill,)),
            )

        error = _fields(caught.value)[0]
        assert error["field"] == "payload.input"
        assert error["reason"] == "CHANNEL_MISMATCH"
        assert error["repair"] == "USE_DECLARED_CHANNEL"

    def test_stdin_contract_rejects_argv_and_returns_only_input_keys(self) -> None:
        skill = _skill(frontmatter=_contract(invocation="stdin", required=("company_id",)))
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report", "argv": ["--company-id", "1"]}),
                context=_context(skills=(skill,)),
            )
        error = _fields(caught.value)[0]
        assert error["use_field"] == "payload.input"
        assert error["allowed_values"] == ["company_id"]

    def test_argv_contract_rejects_missing_required(self) -> None:
        skill = _skill(frontmatter=_contract())

        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"skill_key": "daily-report", "argv": []}),
                context=_context(skills=(skill,)),
            )

        error = _fields(caught.value)[0]
        assert error["field"] == "payload.argv"
        assert error["reason"] == "MISSING_REQUIRED"
        assert error["required"] == ["company-id"]

    def test_argv_contract_rejects_boolean_value(self) -> None:
        skill = _skill(frontmatter=_contract())

        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args(
                    {
                        "skill_key": "daily-report",
                        "argv": ["--company-id", "1", "--no-wecom-push=true"],
                    }
                ),
                context=_context(skills=(skill,)),
            )

        assert _fields(caught.value)[0]["reason"] == "BOOLEAN_MUST_BE_FLAG"

    def test_stdin_contract_accepts_input(self) -> None:
        skill = _skill(frontmatter=_contract(invocation="stdin", required=("company_id",)))

        result = compile_schedule_plan(
            _args({"skill_key": "daily-report", "input": {"company_id": "22921947"}}),
            context=_context(skills=(skill,)),
        )

        assert isinstance(result.plan.payload, SkillPlanPayload)

    def test_zero_argument_contract_accepts_empty_payload(self) -> None:
        skill = _skill(frontmatter=_contract(required=()))

        result = compile_schedule_plan(
            _args({"skill_key": "daily-report", "argv": []}),
            context=_context(skills=(skill,)),
        )

        assert isinstance(result.plan.payload, SkillPlanPayload)


class TestScheduleShape:
    def test_missing_timezone_asks_the_user(self) -> None:
        arguments = _args({"text": "开会"})
        arguments.pop("timezone")
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(arguments, context=_context())
        assert caught.value.code == "SCHEDULE_TIMEZONE_REQUIRED"
        assert _fields(caught.value)[0]["field"] == "timezone"
        assert _fields(caught.value)[0]["repair"] == "ASK_USER_TIMEZONE"
        assert "ask the user" in caught.value.message

    def test_platform_default_fills_a_missing_timezone(self) -> None:
        arguments = _args({"text": "开会"})
        arguments.pop("timezone")

        result = compile_schedule_plan(
            arguments,
            context=_context(default_timezone="America/New_York"),
        )

        assert result.timezone == "America/New_York"
        assert result.recurrence == {
            "kind": "CRON",
            "cron": "0 9 * * *",
            "timezone": "America/New_York",
        }

    def test_explicit_timezone_wins_over_the_platform_default(self) -> None:
        result = compile_schedule_plan(
            _args({"text": "开会"}, timezone="Asia/Tokyo"),
            context=_context(default_timezone="America/New_York"),
        )

        assert result.timezone == "Asia/Tokyo"
        assert result.recurrence is not None
        assert result.recurrence["timezone"] == "Asia/Tokyo"

    def test_invalid_timezone_is_explicit(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, timezone="Mars/Olympus"), context=_context()
            )
        assert caught.value.code == "SCHEDULE_DRAFT_INVALID"
        assert _fields(caught.value)[0]["reason"] == "INVALID_TIMEZONE"

    @pytest.mark.parametrize(
        "cron",
        [
            "0 9 * *",
            "0 9 * * * 2026",
            "not a cron",
            "R * * * *",
            "@hourly",
            "0 9 * * MON",
            "0 9 * * L",
            "0 9 * * 5#2",
            "0 9 31 2 *",
            "60 9 * * *",
            "0 9 * * ?",
        ],
    )
    def test_cron_must_pass_shared_strict_validation(self, cron: str) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, recurrence={"kind": "CRON", "cron": cron}),
                context=_context(),
            )
        assert _fields(caught.value)[0]["field"] == "recurrence.cron"
        assert _fields(caught.value)[0]["reason"] == "INVALID_CRON"

    def test_valid_cron_is_normalized(self) -> None:
        result = compile_schedule_plan(
            _args(
                {"text": "开会"},
                recurrence={"kind": "CRON", "cron": "  */15  9-17 * * 1-5  "},
            ),
            context=_context(),
        )
        assert result.recurrence is not None
        assert result.recurrence["cron"] == "*/15 9-17 * * 1-5"

    def test_once_requires_an_iso_timestamp_with_offset(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args(
                    {"text": "开会"},
                    recurrence={"kind": "ONCE", "run_at": "2026-11-20T09:00:00"},
                ),
                context=_context(),
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "recurrence.run_at"
        assert error["reason"] == "INVALID"

    def test_once_accepts_an_aware_timestamp(self) -> None:
        run_at = datetime(2026, 11, 20, 9, 0, tzinfo=UTC).isoformat()
        result = compile_schedule_plan(
            _args({"text": "开会"}, recurrence={"kind": "ONCE", "run_at": run_at}),
            context=_context(),
        )
        assert result.recurrence is not None
        assert result.recurrence["kind"] == "ONCE"

    def test_current_session_requires_a_conversation(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, session_target="current"), context=_context()
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "session_target"
        assert error["reason"] == "SESSION_CONTEXT_UNAVAILABLE"


class TestDelivery:
    PUSH_ROUTE = DeliveryRouteInput(
        channel="WECOM",
        bot_id="bot-1",
        external_user_id="user-1",
        external_conversation_id="chat-1",
    )

    def test_webchat_defaults_to_no_delivery_intent(self) -> None:
        result = compile_schedule_plan(_args({"text": "开会"}), context=_context())
        assert str(result.plan.delivery.intent) == "NONE"

    def test_webchat_with_bound_outbound_target_defaults_to_push(self) -> None:
        result = compile_schedule_plan(
            _args({"text": "开会"}),
            context=_context(
                delivery_targets=(
                    DeliveryTargetOption(label="WECOM:user-1", route=self.PUSH_ROUTE),
                )
            ),
        )
        assert str(result.plan.delivery.intent) == "PUSH"
        assert result.plan.delivery.route == self.PUSH_ROUTE

    def test_bound_target_order_is_preserved_as_the_default(self) -> None:
        newer = DeliveryRouteInput(
            channel="WECOM", bot_id="bot-new", external_user_id="user-1"
        )
        older = DeliveryRouteInput(
            channel="WECOM", bot_id="bot-old", external_user_id="user-1"
        )
        result = compile_schedule_plan(
            _args({"text": "开会"}),
            context=_context(
                delivery_targets=(
                    DeliveryTargetOption(label="WECOM:user-1", route=newer),
                    DeliveryTargetOption(label="WECOM:user-1#old", route=older),
                )
            ),
        )
        assert result.plan.delivery.route == newer

    def test_push_requires_the_source_chat_route(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, delivery={"intent": "PUSH"}), context=_context()
            )
        error = _fields(caught.value)[0]
        assert error["field"] == "delivery.route"
        assert error["reason"] == "DELIVERY_ROUTE_UNAVAILABLE"
        assert caught.value.code == "SCHEDULE_DELIVERY_UNSUPPORTED"

    def test_daily_report_repairs_wrong_channel_using_frozen_contract(self) -> None:
        key = "daily-duty-report-mssp-local"
        package = SkillPackage.load(Path(__file__).resolve().parents[2] / "skills" / key)
        contract = package.manifest.invocation_contract
        assert contract is not None
        skill = _skill(key=key, frontmatter={"invocation_contract": contract.model_dump(by_alias=True)})
        context = _context(skills=(skill,), entry_channel="WECOM", delivery_route=self.PUSH_ROUTE)
        args = _args(
            {"skill_key": key, "input": {"company_id": "1001"}},
            instruction="每天 9:00 生成客户 1001 前一天的值守日报，并推送到企微。",
            delivery={"intent": "PUSH"},
        )
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(args, context=context)
        error = _fields(caught.value)[0]
        assert error["reason"] == "CHANNEL_MISMATCH"
        assert error["use_field"] == "payload.argv"
        assert "--company-id" in error["allowed_values"]
        assert "company_id" not in error["allowed_values"]

        args["payload"] = json.loads(package.instructions.split("```json\n", 1)[1].split("```", 1)[0])
        result = compile_schedule_plan(args, context=context)
        assert result.plan.delivery.route == self.PUSH_ROUTE
        assert result.plan.payload.argv == ["--company-id", "1001", "--date", "{{previous_day}}"]
        assert result.plan.payload.window.offset == -1
        assert not result.plan.payload.input

    def test_push_uses_the_authenticated_route(self) -> None:
        result = compile_schedule_plan(
            _args({"text": "开会"}, delivery={"intent": "PUSH"}),
            context=_context(entry_channel="WECOM", delivery_route=self.PUSH_ROUTE),
        )
        assert str(result.plan.delivery.intent) == "PUSH"
        assert result.plan.delivery.route == self.PUSH_ROUTE

    def test_model_supplied_route_must_match_the_source_chat(self) -> None:
        other = {
            "channel": "WECOM",
            "bot_id": "bot-2",
            "external_user_id": "user-2",
        }
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, delivery={"intent": "PUSH", "route": other}),
                context=_context(entry_channel="WECOM", delivery_route=self.PUSH_ROUTE),
            )
        assert _fields(caught.value)[0]["reason"] == "ROUTE_NOT_OWNED"

    def test_none_forbids_a_route(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args(
                    {"text": "开会"},
                    delivery={"intent": "NONE", "route": self.PUSH_ROUTE.model_dump()},
                ),
                context=_context(),
            )
        assert _fields(caught.value)[0]["reason"] == "ROUTE_NOT_ALLOWED"

    def test_push_channel_must_be_outbound(self) -> None:
        local = DeliveryRouteInput(
            channel="WEBCHAT", bot_id="bot-1", external_user_id="user-1"
        )
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, delivery={"intent": "PUSH", "route": local.model_dump()}),
                context=_context(entry_channel="WECOM", delivery_route=local),
            )
        error = _fields(caught.value)[0]
        assert error["reason"] == "DELIVERY_CHANNEL_UNSUPPORTED"
        assert error["allowed_values"] == ["WECOM"]


class TestToolsPolicy:
    def test_oversized_skill_tool_fails_before_draft(self) -> None:
        name = "t" * 201
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "tools_allow": [f"SKILL:{SKILL_ID}:{name}"]}),
                context=_context(skills=(_skill(),)),
            )
        assert _fields(caught.value)[0]["field"].startswith("payload.tools_allow")
        assert name not in str(caught.value.data)

    def test_skill_tool_must_belong_to_an_effective_skill(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args(
                    {
                        "prompt": "汇总",
                        "tools_allow": [f"SKILL:{uuid.uuid4()}:report.render"],
                    }
                ),
                context=_context(skills=(_skill(),)),
            )
        error = _fields(caught.value)[0]
        assert error["reason"] == "SKILL_NOT_OWNED"
        assert error["allowed_values"] == ["daily-report"]

    def test_mcp_tool_must_come_from_an_owned_server(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "tools_allow": ["MCP:erp:customer.report"]}),
                context=_context(),
            )
        error = _fields(caught.value)[0]
        assert error["reason"] == "MCP_SERVER_NOT_OWNED"
        assert error["allowed_values"] == ["crm"]

    def test_mcp_tool_must_exist_in_the_owned_catalog(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "tools_allow": ["MCP:crm:customer.delete"]}),
                context=_context(),
            )
        error = _fields(caught.value)[0]
        assert error["reason"] == "TOOL_NOT_OWNED"
        assert error["allowed_values"] == ["MCP:crm:customer.report"]

    def test_unknown_platform_tool_is_rejected(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "tools_allow": ["PLATFORM:rm_rf"]}),
                context=_context(),
            )
        assert _fields(caught.value)[0]["reason"] == "PLATFORM_TOOL_UNKNOWN"

    def test_unattended_turn_cannot_allow_asking_the_user(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "tools_allow": ["PLATFORM:ask_user"]}),
                context=_context(),
            )
        assert _fields(caught.value)[0]["reason"] == "PLATFORM_TOOL_UNKNOWN"

    def test_skill_key_is_compiled_to_a_uuid(self) -> None:
        result = compile_schedule_plan(
            _args({"prompt": "汇总", "tools_allow": ["SKILL:daily-report:report.render"]}),
            context=_context(skills=(_skill(),)),
        )
        assert isinstance(result.plan.payload, AgentTurnPayload)
        assert result.plan.payload.tools_allow == [f"SKILL:{SKILL_ID}:report.render"]

    def test_skill_wildcard_is_rejected_with_explicit_tools(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args(
                    {
                        "prompt": "汇总",
                        "tools_allow": [f"SKILL:{SKILL_ID}:*"],
                    }
                ),
                context=_context(skills=(_skill(),)),
            )

        error = _fields(caught.value)[0]
        assert error["field"] == "payload.tools_allow"
        assert error["reason"] == "TOOL_WILDCARD_UNSUPPORTED"
        assert error["allowed_values"] == [f"SKILL:{SKILL_ID}:execute"]

    def test_wildcard_cannot_be_mixed_with_explicit_tools(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"prompt": "汇总", "tools_allow": ["*", "PLATFORM:current_time"]}),
                context=_context(),
            )
        assert _fields(caught.value)[0]["reason"] == "WILDCARD_MIXED"


class TestConfidenceAndClarification:
    def test_low_confidence_returns_one_business_question(self) -> None:
        result = compile_schedule_plan(
            _args({"prompt": "汇总客户情况"}, confidence=0.2), context=_context()
        )
        assert result.clarification is not None
        assert result.clarification.question
        for internal in ("SKILL_PLAN", "AGENT_TURN", "REMINDER", "mode", "模式"):
            assert internal not in result.clarification.question

    def test_empty_payload_asks_instead_of_guessing(self) -> None:
        result = compile_schedule_plan(
            {
                "instruction": "每天给我看看客户情况",
                "timezone": TZ,
                "recurrence": {"kind": "CRON", "cron": "0 9 * * *"},
            },
            context=_context(),
        )
        assert result.plan is None
        assert result.clarification is not None
        assert "固定的" in result.clarification.question

    def test_confidence_must_be_between_zero_and_one(self) -> None:
        with pytest.raises(ScheduleAuthoringError) as caught:
            compile_schedule_plan(
                _args({"text": "开会"}, confidence=1.5), context=_context()
            )
        assert _fields(caught.value)[0]["field"] == "confidence"
        assert _fields(caught.value)[0]["reason"] == "OUT_OF_RANGE"

    def test_reason_is_a_card_fact_not_a_job_field(self) -> None:
        result = compile_schedule_plan(
            _args({"text": "开会"}, reason="用户要求每天固定提醒"),
            context=_context(),
        )
        assert result.reason == "用户要求每天固定提醒"
        assert "reason" not in result.plan.model_dump(mode="json")
