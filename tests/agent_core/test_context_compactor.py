"""Request-boundary fit_history invariants."""

from __future__ import annotations

from muad_agent_core.context.compactor import (
    OMISSION_MARKER_PREFIX,
    estimate_messages_tokens,
    fit_history,
    history_bytes,
    split_groups,
)
from muad_agent_core.context.plan import ContextPlan
from muad_agent_core.model import ModelMessage, ModelRole, ModelToolCall


def _plan(*, older_count: int = 4, earlier: int | None = 0) -> ContextPlan:
    older = tuple(
        (
            ModelMessage(
                role=ModelRole.USER if index % 2 == 0 else ModelRole.ASSISTANT,
                content=f"old-{index}",
                source_event_id=f"old-{index}",
                source_event_seq=index + 1,
            ),
        )
        for index in range(older_count)
    )
    current = ModelMessage(
        role=ModelRole.USER,
        content="current",
        message_id="current",
        source_event_id="current",
        source_event_seq=99,
    )
    working = (
        (
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(ModelToolCall("call-1", "echo", {}),),
                source_event_seq=100,
            ),
            ModelMessage(
                role=ModelRole.TOOL,
                content="tool result",
                tool_call_id="call-1",
                source_event_seq=101,
            ),
        ),
    )
    return ContextPlan(
        prefix=(),
        older=older,
        pinned=((current,),),
        working=working,
        head_end_seq=2,
        earlier_records=earlier,
    )


def test_fit_protects_head_current_and_latest_round_and_marks_the_gap() -> None:
    plan = _plan()
    compacted, layer = fit_history(plan, budget_tokens=1)

    assert layer is not None and layer.fired
    contents = [message.content for group in compacted.older for message in group]
    assert "old-0" in contents and "old-1" in contents, "head anchor kept"
    assert any(
        OMISSION_MARKER_PREFIX in str(message.content)
        and "当前输入仍然保留" in str(message.content)
        for group in compacted.older
        for message in group
    )
    assert compacted.pinned == plan.pinned
    assert compacted.working == plan.working, "latest complete tool round kept"
    assert layer.dropped_records >= 1
    assert layer.retained_from_seq is not None


def test_no_drop_and_no_gap_returns_the_original_plan() -> None:
    plan = _plan(older_count=2, earlier=0)
    compacted, layer = fit_history(plan, budget_tokens=100_000)

    assert compacted is plan
    assert layer is None
    assert not any(
        OMISSION_MARKER_PREFIX in str(message.content)
        for group in compacted.older
        for message in group
    )


def test_gap_without_loaded_drop_still_gets_a_marker_and_no_coverage() -> None:
    plan = _plan(older_count=2, earlier=5)
    compacted, layer = fit_history(plan, budget_tokens=100_000)

    assert layer is not None and layer.fired and layer.groups == 0
    assert compacted.covered_seq == plan.covered_seq
    assert compacted.material_end_seq == 0
    assert any(
        OMISSION_MARKER_PREFIX in str(message.content)
        for group in compacted.older
        for message in group
    )


def _tool_plan() -> ContextPlan:
    older = (
        (
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(
                    ModelToolCall(
                        "call-read",
                        "read_skill_resource",
                        {"skill_key": "demo", "path": "scripts/fetch.py"},
                    ),
                ),
                source_event_id="older-assistant",
                source_event_seq=1,
            ),
            ModelMessage(
                role=ModelRole.TOOL,
                content="x" * 5000,
                tool_call_id="call-read",
                source_event_id="older-tool",
                source_event_seq=2,
            ),
        ),
    )
    current = ModelMessage(
        role=ModelRole.USER,
        content="current",
        message_id="current",
        source_event_id="current",
        source_event_seq=99,
    )
    return ContextPlan(
        prefix=(),
        older=older,
        pinned=((current,),),
        working=(),
        head_end_seq=None,
        earlier_records=0,
    )


def test_oversized_tool_result_is_degraded_to_a_resumable_placeholder() -> None:
    compacted, layer = fit_history(_tool_plan(), budget_tokens=800)

    assert layer is not None and layer.fired
    assert layer.groups == 0, "内容没丢，只是换成了占位"
    assert layer.degraded_groups == 1
    assert layer.degraded_call_ids == ("call-read",)
    assert layer.degraded_tools == (
        'read_skill_resource{"path": "scripts/fetch.py", "skill_key": "demo"}',
    )
    assert layer.as_layer_payload()["degraded_groups"] == 1
    assert layer.as_layer_payload()["degraded_call_ids"] == ["call-read"]
    tool_group = next(
        group
        for group in compacted.older
        if any(message.role is ModelRole.TOOL for message in group)
    )
    assistant_message, tool_message = tool_group
    assert assistant_message.tool_calls[0].id == "call-read", "配对关系必须保留"
    assert tool_message.tool_call_id == "call-read"
    assert OMISSION_MARKER_PREFIX in str(tool_message.content)
    assert "5000 字节" in str(tool_message.content)


def test_dropped_tool_result_is_named_in_the_marker() -> None:
    compacted, layer = fit_history(_tool_plan(), budget_tokens=45)

    assert layer is not None
    assert layer.groups == 1
    assert layer.degraded_groups == 0
    marker = next(
        str(message.content)
        for group in compacted.older
        for message in group
        if message.role is ModelRole.SYSTEM
    )
    assert "read_skill_resource" in marker
    assert "5000B" in marker
    assert "分段续读" in marker


def test_working_is_filled_before_older_under_tight_budget() -> None:
    def tool_group(
        *, seq: int, call_id: str, path: str, content: str
    ) -> tuple[ModelMessage, ...]:
        return (
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(
                    ModelToolCall(call_id, "read_skill_resource", {"path": path}),
                ),
                source_event_seq=seq,
            ),
            ModelMessage(
                role=ModelRole.TOOL,
                content=content,
                tool_call_id=call_id,
                source_event_seq=seq + 1,
            ),
        )

    older_tool = tool_group(
        seq=3, call_id="older-call", path="scripts/old.py", content="o" * 3000
    )
    working_tool = tool_group(
        seq=10, call_id="working-call", path="scripts/new.py", content="w" * 3000
    )
    latest_round = tool_group(
        seq=20, call_id="latest-call", path="scripts/latest.py", content="latest"
    )
    current = ModelMessage(
        role=ModelRole.USER,
        content="current",
        message_id="current",
        source_event_id="current",
        source_event_seq=99,
    )
    older = (
        (
            ModelMessage(role=ModelRole.USER, content="old-0", source_event_seq=1),
        ),
        (
            ModelMessage(
                role=ModelRole.ASSISTANT, content="old-1", source_event_seq=2
            ),
        ),
        older_tool,
    )
    plan = ContextPlan(
        prefix=(),
        older=older,
        pinned=((current,),),
        working=(working_tool, latest_round),
        head_end_seq=2,
        earlier_records=0,
    )
    protected = [
        older[0],
        older[1],
        (current,),
        latest_round,
    ]
    budget = (
        sum(estimate_messages_tokens(group) for group in protected)
        + estimate_messages_tokens(working_tool)
        + 600
    )
    compacted, layer = fit_history(plan, budget_tokens=budget)

    assert layer is not None and layer.fired
    assert working_tool in compacted.working, "working full result kept first"
    assert any(
        message.content.startswith(OMISSION_MARKER_PREFIX)
        for group in compacted.older
        for message in group
        if message.role is ModelRole.TOOL
    ), "older tool result degraded only after working budget allocated"
    assert layer.degraded_groups == 1
    assert layer.groups == 0


def test_omitted_placeholder_points_to_paged_or_reference_reading() -> None:
    compacted, layer = fit_history(_tool_plan(), budget_tokens=800)

    assert layer is not None and layer.degraded_groups == 1
    placeholder = next(
        str(message.content)
        for group in compacted.older
        for message in group
        if message.role is ModelRole.TOOL
    )
    assert "分页或原文引用续读" in placeholder
    assert "用原参数重新读取" not in placeholder


def test_same_path_with_changed_content_is_not_treated_as_duplicate() -> None:
    def read_group(seq: int, call_id: str, content: str) -> tuple[ModelMessage, ...]:
        return (
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(
                    ModelToolCall(
                        call_id,
                        "read_workspace_file",
                        {"path": "data/companies.json"},
                    ),
                ),
                source_event_seq=seq,
            ),
            ModelMessage(
                role=ModelRole.TOOL,
                content=content,
                tool_call_id=call_id,
                source_event_seq=seq + 1,
            ),
        )

    first = read_group(1, "read-1", '{"version": 1}')
    second = read_group(3, "read-2", '{"version": 2}')
    current = ModelMessage(
        role=ModelRole.USER,
        content="current",
        message_id="current",
        source_event_id="current",
        source_event_seq=99,
    )
    plan = ContextPlan(
        prefix=(),
        older=(),
        pinned=((current,),),
        working=(first, second),
        head_end_seq=None,
        earlier_records=0,
    )
    compacted, layer = fit_history(plan, budget_tokens=100_000)

    assert layer is None
    assert compacted is plan
    assert [group for group in compacted.working] == [first, second]
    assert '{"version": 1}' in str(compacted.working[0][1].content)
    assert '{"version": 2}' in str(compacted.working[1][1].content)


def test_groups_never_leave_an_orphan_tool_message() -> None:
    plan = _plan()
    compacted, _ = fit_history(plan, budget_tokens=1)
    groups = split_groups(
        tuple(message for group in compacted.older for message in group)
        + tuple(message for group in compacted.working for message in group)
    )
    declared = {call.id for group in groups for message in group for call in message.tool_calls}
    assert all(
        message.tool_call_id in declared
        for group in groups
        for message in group
        if message.role is ModelRole.TOOL
    )
    assert history_bytes([message for group in compacted.older for message in group]) > 0
