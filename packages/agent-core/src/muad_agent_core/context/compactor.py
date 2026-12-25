"""Request-boundary context fitting and omission marker.

This module is pure logic: same input, same output; no DB, environment or model calls. The
`ContextPlan` is the only input; `fit_history` is the only place that drops history messages.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..model.budget import MESSAGE_PROTOCOL_OVERHEAD_BYTES
from ..model.provider import ModelMessage, ModelRole, ModelToolCall, text_of

if TYPE_CHECKING:
    from .plan import ContextPlan

Group = tuple[ModelMessage, ...]

#: 被省掉的历史用一条 SYSTEM 消息顶位，形状与语义都区别于真实历史。
OMISSION_MARKER_PREFIX = "[历史裁剪]"
#: 占位保留时，工具参数最多保留多少字符——只够模型认出"读过哪个文件"。
MAX_DEGRADED_ARGUMENT_CHARS = 160
#: marker 与审计里最多列举多少个工具结果。
MAX_TOOL_ENTRIES = 8
#: 参数里优先保留的键；命中就不再塞整个参数对象。
KEY_ARGUMENT_NAMES = ("skill_key", "path", "query", "target")


def message_bytes(message: ModelMessage) -> int:
    """单条消息在请求体里的 UTF-8 字节数（内容 + 思维链 + 工具名与参数）。"""
    size = len(text_of(message.content).encode("utf-8"))
    if message.reasoning_content:
        size += len(message.reasoning_content.encode("utf-8"))
    if message.tool_call_id:
        size += len(message.tool_call_id.encode("utf-8"))
    for call in message.tool_calls:
        size += len(call.name.encode("utf-8"))
        size += len(json.dumps(dict(call.arguments), ensure_ascii=False).encode("utf-8"))
    return size


def history_bytes(messages: Sequence[ModelMessage]) -> int:
    """整段历史的字节数——**单遍**，不逐条重复编码。"""
    return sum(message_bytes(message) for message in messages)


def estimate_message_tokens(message: ModelMessage) -> int:
    """保守估算：1 token ≈ 1 UTF-8 字节 + 每条消息协议开销。"""
    return message_bytes(message) + MESSAGE_PROTOCOL_OVERHEAD_BYTES


def estimate_messages_tokens(messages: Sequence[ModelMessage]) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def _declares(group: Group, tool_call_id: str | None) -> bool:
    if tool_call_id is None:
        return False
    return any(call.id == tool_call_id for message in group for call in message.tool_calls)


def split_groups(messages: Sequence[ModelMessage]) -> tuple[Group, ...]:
    """切成"最小不可分单元"：组从非 TOOL 消息开始，其后的 TOOL 结果并入该组。

    孤儿 TOOL（前面没有任何声明它的 assistant `tool_calls`）整条丢弃——它是历史里既有的坏
    形状，并进任何组都会让压缩产物被供应商直接拒绝。
    """
    groups: list[Group] = []
    current: Group | None = None
    for message in messages:
        if message.role is ModelRole.TOOL:
            if current is not None and _declares(current, message.tool_call_id):
                current = (*current, message)
            continue
        if current is not None:
            groups.append(current)
        current = (message,)
    if current is not None:
        groups.append(current)
    return tuple(groups)


def split_protected_prefix(
    messages: Sequence[ModelMessage],
) -> tuple[tuple[ModelMessage, ...], tuple[ModelMessage, ...]]:
    """切成（受保护前缀, 可压缩的对话区）。

    前缀是开头连续的一段 `role=SYSTEM`：系统提示、memory 注入、摘要前缀都在这一段里。
    """
    index = 0
    while index < len(messages) and messages[index].role is ModelRole.SYSTEM:
        index += 1
    return tuple(messages[:index]), tuple(messages[index:])


@dataclass(frozen=True, slots=True)
class LayerOutcome:
    """一层压缩的结果。`groups` 是丢弃的组数；`degraded_groups` 是占位保留的组数。"""

    layer: str
    fired: bool
    groups: int
    bytes_before: int
    bytes_after: int
    messages: tuple[ModelMessage, ...]
    dropped_records: int = 0
    retained_from_seq: int | None = None
    degraded_groups: int = 0
    degraded_tools: tuple[str, ...] = ()
    degraded_call_ids: tuple[str, ...] = ()

    @property
    def bytes_saved(self) -> int:
        return max(0, self.bytes_before - self.bytes_after)

    def as_layer_payload(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "fired": self.fired,
            "groups": self.groups,
            "bytes_saved": self.bytes_saved,
            "dropped_records": self.dropped_records,
            "retained_from_seq": self.retained_from_seq,
            "degraded_groups": self.degraded_groups,
            "degraded_tools": list(self.degraded_tools),
            "degraded_call_ids": list(self.degraded_call_ids),
        }


def _group_seq(group: Group) -> int:
    return max((message.source_event_seq or 0 for message in group), default=0)


def _group_source_ids(group: Group) -> tuple[str, ...]:
    return tuple(
        message.source_event_id
        for message in group
        if message.source_event_id
    )


def _dropped_record_count(dropped: Sequence[Group]) -> int:
    ids = {source for group in dropped for source in _group_source_ids(group)}
    return len(ids) if ids else len(dropped)


def _latest_complete_tool_round(working: Sequence[Group]) -> int | None:
    for index in range(len(working) - 1, -1, -1):
        if any(message.tool_calls for message in working[index]):
            return index
    return None


def _protected_current_index(plan: ContextPlan) -> int | None:
    """Fallback current-turn index in older when the plan has no current pinned group."""
    if any(
        message.role is ModelRole.USER
        for group in plan.pinned
        for message in group
    ):
        return None
    if plan.run_input is not None:
        return None
    for index in range(len(plan.older) - 1, -1, -1):
        if any(message.role is ModelRole.USER for message in plan.older[index]):
            return index
    return None


def _short_arguments(call: ModelToolCall | None) -> str:
    """把工具参数压成一行摘要，只保留能标识"读过什么"的键。"""
    if call is None or not call.arguments:
        return ""
    picked = {
        key: call.arguments[key] for key in KEY_ARGUMENT_NAMES if key in call.arguments
    }
    payload = picked or dict(call.arguments)
    try:
        rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return ""
    if len(rendered) > MAX_DEGRADED_ARGUMENT_CHARS:
        return rendered[:MAX_DEGRADED_ARGUMENT_CHARS] + "…"
    return rendered


def _tool_labels(groups: Sequence[Group]) -> tuple[str, ...]:
    labels: list[str] = []
    for group in groups:
        for message in group:
            for call in message.tool_calls:
                label = f"{call.name}{_short_arguments(call)}"
                if label not in labels:
                    labels.append(label)
    return tuple(labels[:MAX_TOOL_ENTRIES])


def _degraded_call_ids(groups: Sequence[Group]) -> tuple[str, ...]:
    ids: list[str] = []
    for group in groups:
        for message in group:
            if (
                message.role is ModelRole.TOOL
                and message.tool_call_id
                and message.tool_call_id not in ids
            ):
                ids.append(message.tool_call_id)
    return tuple(ids)


def _dropped_tool_summary(dropped: Sequence[Group]) -> tuple[str, ...]:
    entries: list[str] = []
    for group in dropped:
        calls = {call.id: call for message in group for call in message.tool_calls}
        for message in group:
            if message.role is not ModelRole.TOOL:
                continue
            call = calls.get(message.tool_call_id or "")
            name = call.name if call is not None else "tool"
            size = len(text_of(message.content).encode("utf-8"))
            entry = f"{name}{_short_arguments(call)} {size}B"
            if entry not in entries:
                entries.append(entry)
    return tuple(entries[:MAX_TOOL_ENTRIES])


def _omitted_result_text(call: ModelToolCall | None, message: ModelMessage) -> str:
    size = len(text_of(message.content).encode("utf-8"))
    name = call.name if call is not None else "tool"
    return (
        f"{OMISSION_MARKER_PREFIX} 工具结果已省略：{name}{_short_arguments(call)}，"
        f"原大小 {size} 字节；需要细节时优先按可用分页或原文引用续读，"
        "不要凭记忆猜测内容。"
    )


def _marker_content(
    dropped: Sequence[Group], earlier_records: int | None, *, input_retained: bool,
) -> str:
    known = _dropped_record_count(dropped)
    if earlier_records is None:
        count = max(1, known + 1)
        amount = f"至少 {count} 条"
    else:
        amount = f"{known + earlier_records} 条"
    current = (
        "当前输入仍然保留，请以当前输入和已保留的事实继续。"
        if input_retained else "请使用已保留的对话。"
    )
    omitted = _dropped_tool_summary(dropped)
    detail = (
        "：" + "；".join(omitted) + "。这些内容可用原参数重新读取（支持分段续读）。"
        if omitted else "。"
    )
    return (
        f"{OMISSION_MARKER_PREFIX} 本次请求省略了中间的 {amount} 对话记录"
        f"（消息与工具调用）{detail}{current}只有缺少必要条件时才请用户补充。"
    )


def _protected_older(
    plan: ContextPlan, older: Sequence[Group]
) -> tuple[set[int], int | None]:
    head_indexes = {
        index
        for index, group in enumerate(older)
        if plan.head_end_seq is not None and 0 < _group_seq(group) <= plan.head_end_seq
    }
    fallback = None if plan.pinned else _protected_current_index(plan)
    protected = set(head_indexes)
    if fallback is not None:
        protected.add(fallback)
    return protected, fallback


def _protected_working(working: Sequence[Group]) -> set[int]:
    latest_round = _latest_complete_tool_round(working)
    if latest_round is not None:
        return set(range(latest_round, len(working)))
    return {len(working) - 1} if working else set()


def _protected_tokens(
    plan: ContextPlan,
    older: Sequence[Group],
    working: Sequence[Group],
    protected_older: set[int],
    protected_working: set[int],
) -> int:
    groups = [
        *(older[index] for index in sorted(protected_older)),
        *plan.pinned,
        *(working[index] for index in sorted(protected_working)),
    ]
    return sum(estimate_messages_tokens(group) for group in groups)


def _degrade_group(group: Group) -> Group | None:
    """把组内 tool 结果正文换成占位；带 tool_calls 的 assistant 消息必须原样保留。"""
    calls = {call.id: call for message in group for call in message.tool_calls}
    if not any(message.role is ModelRole.TOOL for message in group):
        return None
    degraded: list[ModelMessage] = []
    for message in group:
        if message.role is not ModelRole.TOOL:
            degraded.append(message)
            continue
        call = calls.get(message.tool_call_id or "")
        degraded.append(replace(message, content=_omitted_result_text(call, message)))
    return tuple(degraded)


def _fill_groups(
    groups: Sequence[Group],
    protected: set[int],
    used: int,
    budget_tokens: int,
) -> tuple[dict[int, Group], dict[int, Group], int]:
    """整组优先、占位次之：返回（全文保留, 占位保留, 已用 token）。"""
    kept: dict[int, Group] = {index: groups[index] for index in protected}
    for index in range(len(groups) - 1, -1, -1):
        if index in kept:
            continue
        size = estimate_messages_tokens(groups[index])
        if used + size <= budget_tokens:
            kept[index] = groups[index]
            used += size
    degraded: dict[int, Group] = {}
    for index in range(len(groups) - 1, -1, -1):
        if index in kept:
            continue
        placeholder = _degrade_group(groups[index])
        if placeholder is None:
            continue
        size = estimate_messages_tokens(placeholder)
        if size >= estimate_messages_tokens(groups[index]) or used + size > budget_tokens:
            continue
        degraded[index] = placeholder
        used += size
    return kept, degraded, used


def _retained(
    groups: Sequence[Group], kept: dict[int, Group], degraded: dict[int, Group]
) -> list[Group]:
    return [
        degraded.get(index, group)
        for index, group in enumerate(groups)
        if index in kept or index in degraded
    ]


def _marker_position(retained_older: Sequence[Group], head_end_seq: int | None) -> int:
    return sum(
        1
        for group in retained_older
        if head_end_seq is not None and 0 < _group_seq(group) <= head_end_seq
    )


def _input_retained(plan: ContextPlan, fallback: int | None) -> bool:
    if fallback is not None:
        return True
    return any(
        message.message_id == plan.run_input.message_id
        if plan.run_input is not None
        else message.role is ModelRole.USER and message.origin != "PREVIOUS_EXCHANGE"
        for group in plan.pinned
        for message in group
    )


def _with_marker(
    plan: ContextPlan,
    retained_older: Sequence[Group],
    retained_working: Sequence[Group],
    dropped: Sequence[Group],
    fallback: int | None,
) -> ContextPlan:
    marker = _marker_content(
        dropped, plan.earlier_records, input_retained=_input_retained(plan, fallback)
    )
    position = _marker_position(retained_older, plan.head_end_seq)
    older_with_marker = [
        *retained_older[:position],
        (ModelMessage(role=ModelRole.SYSTEM, content=marker),),
        *retained_older[position:],
    ]
    return replace(
        plan,
        older=tuple(older_with_marker),
        working=tuple(retained_working),
        material_end_seq=0,
    )


def _fit_outcome(
    older: Sequence[Group],
    working: Sequence[Group],
    fitted: ContextPlan,
    retained_older: Sequence[Group],
    retained_working: Sequence[Group],
    dropped: Sequence[Group],
    degraded: Sequence[Group],
    earlier_records: int | None,
) -> LayerOutcome:
    before = history_bytes(
        [
            *(message for group in older for message in group),
            *(message for group in working for message in group),
        ]
    )
    after_messages = [
        *(message for group in fitted.older for message in group),
        *(message for group in fitted.working for message in group),
    ]
    retained_seqs = [
        _group_seq(group)
        for group in [*retained_older, *retained_working]
        if _group_seq(group) > (fitted.head_end_seq or 0)
    ]
    return LayerOutcome(
        layer="budget",
        fired=True,
        groups=len(dropped),
        bytes_before=before,
        bytes_after=history_bytes(after_messages),
        messages=tuple(after_messages),
        dropped_records=(
            _dropped_record_count(dropped)
            + (earlier_records if earlier_records is not None else 0)
        ),
        retained_from_seq=min(retained_seqs, default=None),
        degraded_groups=len(degraded),
        degraded_tools=_tool_labels(degraded),
        degraded_call_ids=_degraded_call_ids(degraded),
    )


def fit_history(
    plan: ContextPlan,
    *,
    budget_tokens: int,
) -> tuple[ContextPlan, LayerOutcome | None]:
    """Protect prefix/pinned/head/latest round, then fill working before older.

    整组装不下时先尝试占位保留（工具结果换成可续读线索），仍装不下才整组丢弃。
    """
    if isinstance(budget_tokens, bool) or budget_tokens < 1:
        raise ValueError("budget_tokens must be a positive integer")

    older = list(plan.older)
    working = list(plan.working)
    protected_older, fallback = _protected_older(plan, older)
    protected_working = _protected_working(working)
    used = _protected_tokens(plan, older, working, protected_older, protected_working)

    kept_working, degraded_working, used = _fill_groups(
        working, protected_working, used, budget_tokens
    )
    kept_older, degraded_older, _ = _fill_groups(
        older, protected_older, used, budget_tokens
    )

    dropped = [
        *(
            group
            for index, group in enumerate(older)
            if index not in kept_older and index not in degraded_older
        ),
        *(
            group
            for index, group in enumerate(working)
            if index not in kept_working and index not in degraded_working
        ),
    ]
    degraded = [*degraded_older.values(), *degraded_working.values()]
    if not dropped and not degraded and plan.earlier_records == 0:
        return plan, None

    retained_older = _retained(older, kept_older, degraded_older)
    retained_working = _retained(working, kept_working, degraded_working)
    fitted = _with_marker(plan, retained_older, retained_working, dropped, fallback)
    outcome = _fit_outcome(
        older,
        working,
        fitted,
        retained_older,
        retained_working,
        dropped,
        degraded,
        plan.earlier_records,
    )
    return fitted, outcome


@runtime_checkable
class ContextCompactor(Protocol):
    """Request-boundary compression hook; implementations must degrade to no compression."""

    async def compact_plan(self, plan: ContextPlan, *, budget_ratio: float = 1.0) -> ContextPlan: ...


__all__ = [
    "ContextCompactor",
    "Group",
    "LayerOutcome",
    "OMISSION_MARKER_PREFIX",
    "estimate_message_tokens",
    "estimate_messages_tokens",
    "fit_history",
    "history_bytes",
    "message_bytes",
    "split_groups",
    "split_protected_prefix",
]
