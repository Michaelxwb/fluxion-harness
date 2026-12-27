"""Recovery fold: assistant declarations + prepared/completed facts → legal history.

The fold keeps **every** assistant declaration. A declaration without a persisted result is not
"never happened": it gets an explicit `NOT_EXECUTED` / `OUTCOME_UNKNOWN` tool result so the model
sees a complete round and recovery never replays the original arguments.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from ..model.provider import ModelMessage, ModelRole, ModelToolCall
from ..tools.identity import ReadOperation
from ..tools.outcome import DeliveryFact, FailureArtifactRef
from .failure import (
    FailureSignal,
    attempt_identity,
    failure_scope,
    is_effectful,
    record_unverified_write,
    update_failure_state,
)
from .termination import FailureState

NOT_EXECUTED_CODE = "TOOL_NOT_EXECUTED"
OUTCOME_UNKNOWN_CODE = "OUTCOME_UNKNOWN"
RECOVERY_INCONSISTENT_CODE = "TOOL_RECOVERY_INCONSISTENT"
# 审核转人工挂起时，为"已声明但故意未执行"的命令补的合成结果码（方案甲）。
# 语义：已声明、待人工审批、未执行。它有 canonical 结果事实但非真实执行，
# 必须被各"合成/未执行结果"消费点一致地排除（失败计数、限流窗口、收尾决定性失败、恢复一致性）。
COMMAND_REVIEW_PENDING_CODE = "COMMAND_REVIEW_PENDING"
# 集中维护的"合成/未执行结果"集合：凡"有结果事实但不代表真实执行"的码都进这里，
# 各消费点统一引用，避免分散字面量各处漏改。
SYNTHETIC_OR_NOT_EXECUTED_CODES = frozenset(
    {
        NOT_EXECUTED_CODE,
        "TOOL_BUDGET_EXHAUSTED",
        COMMAND_REVIEW_PENDING_CODE,
    }
)
DENIED_BEFORE_PREPARED_CODES = frozenset(
    {
        "TOOL_NOT_FOUND",
        "SCHEMA_INVALID",
        "POLICY_DENIED",
        "TOOL_NOT_EXECUTED",
        "TOOL_BUDGET_EXHAUSTED",
        "TOOL_RETRY_UNSAFE",
        COMMAND_REVIEW_PENDING_CODE,
    }
)


class RecoveryState(StrEnum):
    NO_FACTS = "NO_FACTS"
    DECLARED_ONLY = "DECLARED_ONLY"
    PREPARED_PARTIAL = "PREPARED_PARTIAL"
    PREPARED_ONLY = "PREPARED_ONLY"
    OPERATION_READY = "OPERATION_READY"
    OPERATION_PENDING = "OPERATION_PENDING"
    OPERATION_WITHOUT_CHILD = "OPERATION_WITHOUT_CHILD"
    DENIED_BEFORE_PREPARED = "DENIED_BEFORE_PREPARED"
    SYNC_UNKNOWN = "SYNC_UNKNOWN"
    COMPLETED = "COMPLETED"


class RecoveryConsistencyError(RuntimeError):
    def __init__(self, call_id: str, detail: str) -> None:
        self.call_id = call_id
        super().__init__(f"{RECOVERY_INCONSISTENT_CODE}: {call_id}: {detail}")


@dataclass(frozen=True, slots=True)
class DeclaredCall:
    call_id: str
    tool_name: str
    model_name: str
    arguments: Mapping[str, Any]
    provider_id: str | None = None


@dataclass(frozen=True, slots=True)
class PreparedFact:
    call_id: str
    tool_name: str
    args_hash: str
    source: str
    skill_id: str | None = None
    skill_key: str | None = None
    execution_mode: str | None = None
    retry_safety: str = "NON_RETRYABLE"
    effect: str = "EXTERNAL"
    write_targets: frozenset[str] = frozenset()
    write_operation_key: str | None = None
    read_operation: ReadOperation | None = None


@dataclass(frozen=True, slots=True)
class CompletedFact:
    call_id: str
    tool_name: str
    status: str
    content: str
    business_status: str = "NOT_APPLICABLE"
    failure_layer: str = "NONE"
    error_code: str | None = None
    error_message: str = ""
    retryable: bool = False
    exit_code: int | None = None
    review_progress: tuple[str, int, int, int, str] | None = None
    artifacts: tuple[Mapping[str, Any], ...] = ()
    follow_ups: tuple[Mapping[str, Any], ...] = ()
    agent_disposition: str = "CONTINUE"
    scope: str = "CALL"
    security_disposition: str = "NORMAL"
    stop_confirmed: bool = True
    sent: bool = False
    outcome_known: bool = True
    handler_entered: bool | None = None
    attempt: str | None = None
    read_scope: str | None = None
    source_tool_call_id: str = ""
    action_owner: str | None = None
    hint_known: bool | None = None
    artifact_refs: tuple[FailureArtifactRef, ...] = ()
    required_count: int = 0
    all_required_registered: bool = False
    registration_failures: tuple[dict[str, str], ...] = ()
    delivery_fact: DeliveryFact | None = None


@dataclass(frozen=True, slots=True)
class OperationFact:
    call_id: str
    status: str
    result: str | None = None
    task_id: str | None = None


@dataclass(frozen=True, slots=True)
class CallFacts:
    declaration: DeclaredCall
    prepared: PreparedFact | None = None
    completed: CompletedFact | None = None
    operation: OperationFact | None = None


@dataclass(frozen=True, slots=True)
class FoldedTurn:
    assistant: ModelMessage
    calls: tuple[CallFacts, ...]


@dataclass(frozen=True, slots=True)
class RecoveryFold:
    turns: tuple[FoldedTurn, ...]
    calls: tuple[CallFacts, ...]
    has_any_fact: bool
    unresolved: tuple[PreparedFact, ...] = ()
    attempts: int = 0


def synthetic_result(payload: Mapping[str, object]) -> bool:
    outcome = payload.get("outcome")
    return isinstance(outcome, Mapping) and outcome.get("error_code") in SYNTHETIC_OR_NOT_EXECUTED_CODES


def verified_completion(payload: Mapping[str, object]) -> bool:
    if synthetic_result(payload):
        return False
    outcome = payload.get("outcome")
    if not isinstance(outcome, Mapping) or outcome.get("stop_confirmed") is False:
        return False
    if payload.get("handler_entered") is False:
        return outcome.get("sent") is not True
    return outcome.get("outcome_known") is True and (
        payload.get("handler_entered") is True or outcome.get("sent") is True
        or outcome.get("business_status") == "SUCCEEDED"
    )


class OpenWrites:
    """Track only unresolved dispatches. A late, ambiguous answer cannot close either write."""

    def __init__(self) -> None:
        self.pending: dict[str, PreparedFact] = {}
        self.ambiguous: set[str] = set()
        self.earlier: list[PreparedFact] = []

    def declare(self, ids: Iterable[str]) -> None:
        for key, count in Counter(ids).items():
            if count > 1 or key in self.pending:
                self.ambiguous.add(key)

    def start(self, prepared: PreparedFact) -> None:
        key = prepared.call_id
        if key in self.pending:
            self.earlier.append(self.pending.pop(key))
            self.ambiguous.add(key)
        if is_effectful(prepared.effect, prepared.retry_safety):
            self.pending[key] = prepared

    def complete(self, key: str, payload: Mapping[str, object]) -> None:
        fact = self.pending.get(key)
        if fact is None or key in self.ambiguous or synthetic_result(payload):
            return
        if payload.get("tool_name") not in (None, fact.tool_name):
            return
        if verified_completion(payload):
            del self.pending[key]
        else:
            # An unverified result cannot be superseded by another result with only the same ID.
            self.ambiguous.add(key)

    def handoff(self, key: str) -> None:
        if key not in self.ambiguous:
            self.pending.pop(key, None)

    def unresolved(self) -> Iterable[PreparedFact]:
        yield from self.earlier
        yield from self.pending.values()


def _declarations(payload: Mapping[str, Any]) -> Iterable[DeclaredCall]:
    for entry in payload.get("tool_calls") or ():
        if not isinstance(entry, Mapping):
            continue
        key = entry.get("id")
        internal = entry.get("registry_name") or entry.get("name")
        if isinstance(key, str) and key and isinstance(internal, str) and internal:
            yield DeclaredCall(
                key, internal, str(entry.get("name") or internal), dict(entry.get("arguments") or {}),
                provider_id=raw if isinstance(raw := entry.get("provider_id"), str) else None,
            )


def _turn(payload: Mapping[str, Any], calls: tuple[CallFacts, ...]) -> FoldedTurn:
    reasoning = payload.get("reasoning_content")
    return FoldedTurn(ModelMessage(
        role=ModelRole.ASSISTANT,
        content=str(payload.get("text") or ""),
        tool_calls=tuple(
            ModelToolCall(d.call_id, d.model_name, dict(d.arguments), d.provider_id)
            for d in (call.declaration for call in calls)
        ),
        reasoning_content=reasoning if isinstance(reasoning, str) and reasoning else None,
    ), calls)


def _operation(key: str, kind: str, payload: Mapping[str, Any]) -> OperationFact | None:
    task, operation = payload.get("task_id"), payload.get("operation_id")
    if not isinstance(task, str) or not task or not isinstance(operation, str) or not operation:
        return None
    if kind == "TOOL_TASK_ACCEPTED":
        return OperationFact(key, str(payload.get("task_status") or "SUBMITTED"), task_id=task)
    result = payload.get("content")
    return OperationFact(key, str(payload.get("terminal_status") or "COMPLETED"),
                         result if isinstance(result, str) else None, task)


def _advance(
    facts: CallFacts, kind: str, payload: Mapping[str, Any], writes: OpenWrites,
) -> CallFacts:
    key = facts.declaration.call_id
    if kind == "TOOL_CALL_STARTED" or kind == "TOOL_CALL" and payload.get("state") == "STARTED":
        prepared = prepared_fact(key, payload)
        writes.start(prepared)
        return CallFacts(facts.declaration, prepared)
    if key in writes.ambiguous:
        return facts
    if kind in {"TOOL_TASK_ACCEPTED", "BACKGROUND_RESULT"} and facts.prepared:
        operation = _operation(key, kind, payload)
        if operation and (not facts.operation or facts.operation.task_id == operation.task_id):
            writes.handoff(key)
            return replace(facts, operation=operation)
    if kind != "TOOL_CALL" or payload.get("state") != "COMPLETED":
        return facts
    if facts.prepared and synthetic_result(payload):
        return facts
    if facts.completed and facts.completed.error_code not in SYNTHETIC_OR_NOT_EXECUTED_CODES:
        return facts
    if facts.prepared and payload.get("tool_name") not in (None, facts.prepared.tool_name):
        return facts
    writes.complete(key, payload)
    return replace(facts, completed=_completed_fact(key, payload))


def fold_events(events: Sequence[Mapping[str, Any]]) -> RecoveryFold:
    """Resolve each position before building turns so late events cannot leave stale copies."""
    calls: list[CallFacts] = []
    positions: dict[str, int] = {}
    turns: list[tuple[Mapping[str, Any], int, int]] = []
    writes = OpenWrites()
    starts = 0
    for event in events:
        kind, payload = event.get("event_type"), event.get("payload")
        if not isinstance(kind, str) or not isinstance(payload, Mapping):
            continue
        if kind == "ASSISTANT_TURN":
            first = len(calls)
            for declaration in _declarations(payload):
                positions[declaration.call_id] = len(calls)
                calls.append(CallFacts(declaration))
            if first < len(calls):
                writes.declare(call.declaration.call_id for call in calls[first:])
                turns.append((payload, first, len(calls)))
            continue
        key = payload.get("tool_call_id") or payload.get("source_tool_call_id")
        if not isinstance(key, str) or not key:
            continue
        pos = positions.get(key)
        if kind == "TOOL_CALL_STARTED" or kind == "TOOL_CALL" and payload.get("state") == "STARTED":
            if pos is None:
                writes.start(prepared_fact(key, payload))
                continue
            if key not in writes.ambiguous:
                starts += 1
        if pos is not None:
            calls[pos] = _advance(calls[pos], kind, payload, writes)
    denied = sum(1 for c in calls if not c.prepared and c.completed
                 and c.completed.error_code not in SYNTHETIC_OR_NOT_EXECUTED_CODES)
    return RecoveryFold(
        tuple(_turn(payload, tuple(calls[a:b])) for payload, a, b in turns),
        tuple(calls), bool(calls), tuple(writes.unresolved()), starts + denied,
    )


def _recovered_signal(call: CallFacts, completed: CompletedFact) -> FailureSignal:
    prepared = call.prepared
    effectful = bool(prepared and is_effectful(prepared.effect, prepared.retry_safety))
    read = prepared.read_operation if prepared else None
    read_scope = read.scope if read else completed.read_scope
    scope = read_scope or failure_scope(
        completed.tool_name or call.declaration.tool_name,
        skill_key=prepared.skill_key if prepared else None,
        skill_id=prepared.skill_id if prepared else None,
    )
    args_hash = read.parameters_hash if read else prepared.args_hash if prepared else None
    attempt = completed.attempt or (attempt_identity(scope, args_hash) if args_hash else None)
    return FailureSignal(
        tool=scope, tool_call_id=completed.call_id,
        business_status=completed.business_status, failure_layer=completed.failure_layer,
        error_code=completed.error_code, exit_code=completed.exit_code,
        message=completed.error_message,
        retryable=completed.retryable, evidence_preview=completed.content[:1024],
        agent_disposition=completed.agent_disposition,
        scope=completed.scope,
        security_disposition=completed.security_disposition,
        stop_confirmed=completed.stop_confirmed,
        attempt=attempt,
        read_scope=read_scope,
        source_call_id=completed.source_tool_call_id,
        action_owner=completed.action_owner,
        hint_known=completed.hint_known,
        external_started=effectful and completed.handler_entered is not False,
        retry_safety=prepared.retry_safety if prepared else "NON_RETRYABLE",
        write_targets=prepared.write_targets if prepared else frozenset(),
        write_operation_key=prepared.write_operation_key if prepared else None,
        sent=completed.sent, outcome_known=completed.outcome_known,
        review_progress=completed.review_progress,
        artifact_refs=completed.artifact_refs,
        required_count=completed.required_count,
        all_required_registered=completed.all_required_registered,
        registration_failures=completed.registration_failures,
        delivery_fact=completed.delivery_fact,
    )


def replay_failure_state(fold: RecoveryFold, *, max_identical_failures: int) -> FailureState:
    state = FailureState()
    for call in fold.calls:
        completed = call.completed
        if completed is not None and completed.error_code not in SYNTHETIC_OR_NOT_EXECUTED_CODES:
            state = update_failure_state(
                state, _recovered_signal(call, completed), max_identical_failures=max_identical_failures,
            )
    for fact in fold.unresolved:
        state = record_unverified_write(
            state, fact.write_targets, fact.write_operation_key,
            fallback_target=f"tool:{fact.tool_name or 'unknown'}", source_call_id=fact.call_id,
            retry_safety=fact.retry_safety,
        )
    return state


def recover_call(
    facts: CallFacts,
    *,
    async_tools: Collection[str] = (),
) -> tuple[RecoveryState, str | None]:
    """Return the per-call recovery state and the model-visible result content."""
    call = facts.declaration
    if facts.completed is not None:
        if facts.prepared is not None:
            return RecoveryState.COMPLETED, facts.completed.content
        if (
            facts.completed.handler_entered is False
            or facts.completed.status == "BLOCKED"
            or facts.completed.error_code in DENIED_BEFORE_PREPARED_CODES
        ):
            return RecoveryState.DENIED_BEFORE_PREPARED, facts.completed.content
        raise RecoveryConsistencyError(
            call.call_id,
            "completed event has no prepared fact and is not a pre-execution denial",
        )
    if facts.operation is not None:
        if _operation_ready(facts.operation):
            return RecoveryState.OPERATION_READY, facts.operation.result
        if facts.operation.task_id is None:
            return RecoveryState.OPERATION_WITHOUT_CHILD, None
        return RecoveryState.OPERATION_PENDING, None
    if facts.prepared is not None:
        if call.tool_name in async_tools or facts.prepared.execution_mode == "ASYNC":
            return RecoveryState.PREPARED_ONLY, _not_executed()
        return RecoveryState.SYNC_UNKNOWN, _outcome_unknown()
    return RecoveryState.DECLARED_ONLY, _not_executed()


def history_messages(fold: RecoveryFold, *, async_tools: Collection[str] = ()) -> tuple[ModelMessage, ...]:
    """Render a legal round: assistant declaration followed by one result per declared call."""
    messages: list[ModelMessage] = []
    for turn in fold.turns:
        messages.append(turn.assistant)
        follow_ups: list[ModelMessage] = []
        for call in turn.calls:
            state, content = recover_call(call, async_tools=async_tools)
            if content is None:
                content = _pending_content(state)
            messages.append(
                ModelMessage(
                    role=ModelRole.TOOL,
                    content=content,
                    tool_call_id=call.declaration.call_id,
                )
            )
            if call.completed is not None:
                follow_ups.extend(follow_up_messages(call.completed.follow_ups))
        messages.extend(follow_ups)
    return tuple(messages)


def follow_up_messages(
    follow_ups: Sequence[Mapping[str, Any]],
) -> tuple[ModelMessage, ...]:
    """Follow-up 只恢复引用，不伪造图片字节；artifact ID 必须保留。"""
    messages: list[ModelMessage] = []
    for follow_up in follow_ups:
        artifact_id = follow_up.get("artifact_id")
        text = follow_up.get("text")
        if not isinstance(text, str) or not text:
            text = f"[follow-up {follow_up.get('kind', 'artifact')}]"
        if isinstance(artifact_id, str) and artifact_id:
            text = f"{text} [artifact_id={artifact_id}]"
        messages.append(ModelMessage(role=ModelRole.USER, content=text))
    return tuple(messages)


def active_skills(fold: RecoveryFold) -> tuple[str, ...]:
    """Completed `load_skill` results are the durable source of active skills."""
    keys: list[str] = []
    for call in fold.calls:
        if call.declaration.tool_name != "load_skill" or call.completed is None:
            continue
        if call.completed.status != "OK":
            continue
        key = call.declaration.arguments.get("skill_key")
        if isinstance(key, str) and key:
            keys.append(key)
    return tuple(dict.fromkeys(keys))


def turn_state(calls: Sequence[CallFacts], *, async_tools: Collection[str] = ()) -> RecoveryState:
    """Classify one assistant turn (PREPARED_PARTIAL when some calls advanced and some did not)."""
    if not calls:
        return RecoveryState.NO_FACTS
    states = [recover_call(call, async_tools=async_tools)[0] for call in calls]
    if all(state is RecoveryState.COMPLETED for state in states):
        return RecoveryState.COMPLETED
    if any(state is RecoveryState.COMPLETED for state in states):
        return RecoveryState.PREPARED_PARTIAL
    if all(state is RecoveryState.DECLARED_ONLY for state in states):
        return RecoveryState.DECLARED_ONLY
    return states[0]


def prepared_fact(call_id: str, payload: Mapping[str, Any]) -> PreparedFact:
    targets = payload.get("write_targets")
    operation_key = payload.get("write_operation_key")
    read_scope, read_hash = payload.get("read_scope"), payload.get("read_parameters_hash")
    source = str(payload.get("source") or "PLATFORM")
    retry_safety = str(payload.get("retry_safety") or "NON_RETRYABLE")
    effect = str(payload.get("effect") or "EXTERNAL")
    if source == "MCP" and retry_safety != "READ_ONLY":
        effect = "EXTERNAL"
    return PreparedFact(
        call_id=call_id,
        tool_name=str(payload.get("name") or ""),
        args_hash=str(payload.get("args_hash") or ""),
        source=source,
        skill_id=payload.get("skill_id") if isinstance(payload.get("skill_id"), str) else None,
        skill_key=payload.get("skill_key") if isinstance(payload.get("skill_key"), str) else None,
        execution_mode=(
            payload.get("execution_mode")
            if isinstance(payload.get("execution_mode"), str)
            else None
        ),
        retry_safety=retry_safety,
        effect=effect,
        write_targets=frozenset(v for v in targets if isinstance(v, str))
        if isinstance(targets, list | tuple) else frozenset(),
        write_operation_key=operation_key if isinstance(operation_key, str) and operation_key else None,
        read_operation=ReadOperation(read_scope, read_hash)
        if isinstance(read_scope, str) and isinstance(read_hash, str) else None,
    )


def _progress_fact(value: object) -> tuple[str, int, int, int, str] | None:
    if not isinstance(value, list | tuple):
        return None
    if len(value) == 3:
        draft, revision, errors = value
        if isinstance(draft, str) and type(revision) is int and type(errors) is int:
            # Old events have no findings digest; leave it empty so restore never false-stops.
            return draft, revision, errors, 0, ""
        return None
    if len(value) == 5:
        draft, revision, errors, warnings, digest = value
        if (
            isinstance(draft, str)
            and type(revision) is int
            and type(errors) is int
            and type(warnings) is int
            and isinstance(digest, str)
        ):
            return draft, revision, errors, warnings, digest
    return None


def _completed_fact(call_id: str, payload: Mapping[str, Any]) -> CompletedFact:
    outcome = payload.get("outcome")
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    phase = payload.get("handler_entered")
    attempt = payload.get("attempt")
    content = payload.get("content")
    if not isinstance(content, str):
        legacy = payload.get("result")
        content = legacy if isinstance(legacy, str) else ""
    return CompletedFact(
        call_id=call_id,
        tool_name=str(payload.get("tool_name") or ""),
        status=str(payload.get("status") or "ERROR"),
        content=content,
        business_status=str(outcome_map.get("business_status") or "NOT_APPLICABLE"),
        failure_layer=str(outcome_map.get("failure_layer") or "NONE"),
        error_code=(
            outcome_map.get("error_code")
            if isinstance(outcome_map.get("error_code"), str)
            else None
        ),
        error_message=(
            str(outcome_map["error_message"])
            if isinstance(outcome_map.get("error_message"), str)
            else ""
        ),
        retryable=outcome_map.get("retryable") is True,
        exit_code=outcome_map.get("exit_code") if type(outcome_map.get("exit_code")) is int else None,
        review_progress=_progress_fact(outcome_map.get("review_progress")),
        agent_disposition=str(outcome_map.get("agent_disposition") or "CONTINUE"),
        scope=str(outcome_map.get("scope") or "CALL"),
        security_disposition=str(outcome_map.get("security_disposition") or "NORMAL"),
        stop_confirmed=outcome_map.get("stop_confirmed") is not False,
        sent=outcome_map.get("sent") is True,
        outcome_known=outcome_map.get("outcome_known") is not False,
        handler_entered=phase if isinstance(phase, bool) else None,
        attempt=attempt if isinstance(attempt, str) else None,
        read_scope=payload["read_scope"] if isinstance(payload.get("read_scope"), str) else None,
        source_tool_call_id=(
            source
            if isinstance(source := outcome_map.get("source_tool_call_id"), str)
            else ""
        ),
        action_owner=(
            owner
            if isinstance(owner := outcome_map.get("action_owner"), str)
            and owner in {"USER", "ADMIN", "NONE"}
            else None
        ),
        hint_known=(
            outcome_map["hint_known"]
            if isinstance(outcome_map.get("hint_known"), bool)
            else None
        ),
        artifact_refs=_artifact_refs(outcome_map.get("artifact_refs")),
        required_count=(
            outcome_map["required_count"]
            if isinstance(outcome_map.get("required_count"), int)
            and not isinstance(outcome_map.get("required_count"), bool)
            and outcome_map["required_count"] >= 0
            else 0
        ),
        all_required_registered=outcome_map.get("all_required_registered") is True,
        registration_failures=_registration_failures(
            outcome_map.get("registration_failures")
        ),
        delivery_fact=DeliveryFact.from_payload(outcome_map.get("delivery_fact")),

        artifacts=tuple(
            item for item in payload.get("artifacts") or () if isinstance(item, Mapping)
        ),
        follow_ups=tuple(
            item for item in payload.get("follow_ups") or () if isinstance(item, Mapping)
        ),
    )


def _artifact_refs(raw: object) -> tuple[FailureArtifactRef, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    refs = [FailureArtifactRef.from_payload(entry) for entry in raw]
    return tuple(ref for ref in refs if ref is not None)


def _registration_failures(raw: object) -> tuple[dict[str, str], ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    failures: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        relative_path = entry.get("relative_path")
        error_code = entry.get("error_code")
        if isinstance(relative_path, str) and isinstance(error_code, str):
            failures.append(
                {"relative_path": relative_path[:512], "error_code": error_code[:128]}
            )
    return tuple(failures)


def _operation_ready(operation: OperationFact) -> bool:
    return operation.result is not None and operation.status in {
        "READY",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "TIMED_OUT",
    }


def _pending_content(state: RecoveryState) -> str:
    return json.dumps(
        {
            "status": "PENDING",
            "recovery_state": str(state),
            "message": "the call is owned by a pending operation; wait for its result",
        },
        ensure_ascii=False,
    )


def _not_executed() -> str:
    return json.dumps(
        {
            "error": {
                "code": NOT_EXECUTED_CODE,
                "message": "call was declared but not executed before recovery; decide whether to retry",
            }
        },
        ensure_ascii=False,
    )


def _outcome_unknown() -> str:
    return json.dumps(
        {
            "error": {
                "code": OUTCOME_UNKNOWN_CODE,
                "message": "the call was sent but no result was persisted; verify before retrying",
                "retryable": False,
            }
        },
        ensure_ascii=False,
    )


__all__ = [
    "COMMAND_REVIEW_PENDING_CODE",
    "DENIED_BEFORE_PREPARED_CODES",
    "NOT_EXECUTED_CODE",
    "OUTCOME_UNKNOWN_CODE",
    "RECOVERY_INCONSISTENT_CODE",
    "SYNTHETIC_OR_NOT_EXECUTED_CODES",
    "CallFacts",
    "CompletedFact",
    "DeclaredCall",
    "FoldedTurn",
    "OperationFact",
    "PreparedFact",
    "RecoveryConsistencyError",
    "RecoveryFold",
    "RecoveryState",
    "active_skills",
    "fold_events",
    "history_messages",
    "prepared_fact",
    "recover_call",
    "turn_state",
    "_pending_content",
]
