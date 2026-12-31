"""Failure, progress and retry decisions shared by live execution and recovery."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from muad_contracts.platform_settings import MIN_IDENTICAL_FAILURES

from ..tools.outcome import (
    FAILURE_STATUSES,
    SANDBOX_OUTPUT_LIMIT,
    SKILL_OUTPUT_PATH_INVALID,
    SKILL_STDOUT_LIMIT,
    AgentDisposition,
    BusinessStatus,
    DeliveryFact,
    FailureArtifactRef,
    FailureLayer,
    FailureScope,
    SecurityDisposition,
)
from .termination import FailureEvidence, FailureState, ReviewState

#: Why the pre-dispatch gate refused a call. Frozen into the tool error and failure state.
RETRY_GATE_BLOCKED_ATTEMPT = "BLOCKED_ATTEMPT"
RETRY_GATE_UNVERIFIED_WRITE = "UNVERIFIED_WRITE"
RETRY_GATE_GUARDED = "RETRY_GUARDED"


@dataclass(frozen=True, slots=True)
class FailureSignal:
    tool: str
    tool_call_id: str = ""
    business_status: str = BusinessStatus.NOT_APPLICABLE.value
    failure_layer: str = FailureLayer.NONE.value
    error_code: str | None = None
    message: str = ""
    exit_code: int | None = None
    retryable: bool = False
    agent_disposition: str = "CONTINUE"
    retry_disposition: str = "ALLOW"
    scope: str = "CALL"
    sent: bool = False
    outcome_known: bool = True
    evidence_status: str = "CONFIRMED"
    retry_after: str | None = None
    security_disposition: str = "NORMAL"
    boundary_kind: str = "NONE"
    stop_confirmed: bool = True
    evidence_preview: str = ""
    action_owner: str | None = None
    hint_known: bool | None = None
    occurred_at: str = ""
    attempt: str | None = None
    read_scope: str | None = None
    #: The call that originally produced the failure this gate/signal points at.
    source_call_id: str = ""
    external_started: bool = False
    retry_safety: str = "NON_RETRYABLE"
    write_targets: frozenset[str] = frozenset()
    write_operation_key: str | None = None
    review_progress: tuple[str, int, int, int, str] | None = None
    artifact_refs: tuple[FailureArtifactRef, ...] = ()
    required_count: int = 0
    all_required_registered: bool = False
    registration_failures: tuple[dict[str, str], ...] = ()
    delivery_fact: DeliveryFact | None = None


def is_effectful(effect: str, retry_safety: str) -> bool:
    # A distinct model call has a new operation identity, even for a declared idempotent tool.
    return effect != "READ" and retry_safety != "READ_ONLY"


def failure_scope(tool: str, *, skill_key: str | None = None, skill_id: object = None) -> str:
    if skill_key:
        return "skill:" + skill_key
    return "skill:" + str(skill_id) if skill_id else tool


def attempt_identity(scope: str, args_hash: str) -> str:
    return f"{scope}:{args_hash}"


def denied_read_attempt(scope: str) -> str:
    return attempt_identity(scope, "permission")


def overlaps_unknown_write(unknown: frozenset[str], targets: frozenset[str]) -> bool:
    """New writes always carry a bounded target; no legacy wildcard is accepted."""
    return bool(unknown & targets)


def unverified_write_sources(
    state: FailureState,
    targets: frozenset[str],
    operation_key: str | None,
    *,
    fallback_target: str,
    retry_safety: str = "NON_RETRYABLE",
) -> frozenset[str] | None:
    """Return the candidate source call IDs when the write cannot be verified.

    ``None`` means no unverified write overlaps. An empty set means a write is
    unknown but no unique source can be proven (legacy state or conflicting
    sources); callers must not guess one.
    """
    bounded_targets = targets or frozenset({fallback_target})
    sources: set[str] = set()
    matched = False
    for target in state.unknown_write_targets & bounded_targets:
        matched = True
        source = state.unknown_target_sources.get(target)
        sources.add(source or "")
    for key, unknown_targets in state.unknown_write_operations.items():
        same = key == operation_key
        if (same and retry_safety == "IDEMPOTENT" and key in state.idempotent_operations
                and targets and targets == unknown_targets):
            continue
        if same or overlaps_unknown_write(unknown_targets, bounded_targets):
            matched = True
            sources.add(state.unknown_operation_sources.get(key) or "")
    if "" in sources:
        return frozenset()
    return frozenset(sources) if matched else None


def has_unverified_write(
    state: FailureState,
    targets: frozenset[str],
    operation_key: str | None,
    *,
    fallback_target: str,
    retry_safety: str = "NON_RETRYABLE",
) -> bool:
    return unverified_write_sources(
        state,
        targets,
        operation_key,
        fallback_target=fallback_target,
        retry_safety=retry_safety,
    ) is not None


def record_unverified_write(
    state: FailureState,
    targets: frozenset[str],
    operation_key: str | None,
    *,
    fallback_target: str,
    source_call_id: str = "",
    retry_safety: str = "NON_RETRYABLE",
) -> FailureState:
    bounded_targets = targets or frozenset({fallback_target})
    if operation_key is None:
        target_sources = dict(state.unknown_target_sources)
        for target in bounded_targets:
            if target not in target_sources and source_call_id:
                target_sources[target] = source_call_id
        return replace(
            state,
            unknown_write_targets=state.unknown_write_targets | bounded_targets,
            unknown_target_sources=target_sources,
        )
    previous = state.unknown_write_operations.get(operation_key, frozenset())
    safe = state.idempotent_operations
    if retry_safety == "IDEMPOTENT" and targets and not previous:
        safe = safe | {operation_key}
    elif retry_safety != "IDEMPOTENT" or previous != targets:
        safe = safe - {operation_key}
    operation_sources = dict(state.unknown_operation_sources)
    if operation_key not in operation_sources and source_call_id:
        operation_sources[operation_key] = source_call_id
    return replace(
        state,
        unknown_write_operations={
            **state.unknown_write_operations, operation_key: previous | bounded_targets,
        },
        unknown_operation_sources=operation_sources,
        idempotent_operations=safe,
    )


def clear_unverified_write(state: FailureState, operation_key: str | None) -> FailureState:
    if operation_key is None or operation_key not in state.unknown_write_operations:
        return state
    return replace(
        state,
        unknown_write_operations={
            key: value for key, value in state.unknown_write_operations.items() if key != operation_key
        },
        idempotent_operations=state.idempotent_operations - {operation_key},
        unknown_operation_sources={
            key: value
            for key, value in state.unknown_operation_sources.items()
            if key != operation_key
        },
    )


def is_hard_tool_failure(failure: FailureEvidence) -> bool:
    return (
        failure.code in {"LOCAL_BUDGET_EXHAUSTED", "EGRESS_STOP_UNCONFIRMED", "EGRESS_METERING_UNAVAILABLE"}
        or failure.agent_disposition == AgentDisposition.STOP
        or failure.scope == FailureScope.RUN
        or failure.security_disposition == SecurityDisposition.VIOLATION
        or not failure.stop_confirmed
    )


#: 输出边界 CONTENT failure 的关联解除仅适用于可补救的两个错误码。
OUTPUT_BOUNDARY_REMEDIABLE_CODES = frozenset({SKILL_STDOUT_LIMIT, SANDBOX_OUTPUT_LIMIT})
#: 所有输出边界失败：必须走关联判定，不允许同工具成功直接清除 pending。
OUTPUT_BOUNDARY_CODES = OUTPUT_BOUNDARY_REMEDIABLE_CODES | {SKILL_OUTPUT_PATH_INVALID}


def _ref_key(artifact_id: str, version: str, checksum: str) -> tuple[str, str, str]:
    return artifact_id, version, checksum


def _artifact_key(ref: FailureArtifactRef) -> tuple[str, str, str]:
    return _ref_key(ref.artifact_id, ref.version, ref.checksum)


def _delivery_key(fact: DeliveryFact) -> tuple[str, str, str]:
    return _ref_key(fact.artifact_id, fact.version, fact.checksum)


def _is_output_boundary_failure(evidence: FailureEvidence | None) -> bool:
    return (
        evidence is not None
        and evidence.failure_layer == "CONTENT"
        and evidence.code in OUTPUT_BOUNDARY_CODES
    )


def _scoped_confirmed(
    evidence: FailureEvidence, confirmed: frozenset[FailureArtifactRef]
) -> frozenset[FailureArtifactRef]:
    if not evidence.tool_call_id:
        return confirmed
    return frozenset(
        ref for ref in confirmed if ref.tool_call_id in {evidence.tool_call_id, ""}
    )


def _upsert_pending_output(
    pending: tuple[FailureEvidence, ...], evidence: FailureEvidence
) -> tuple[FailureEvidence, ...]:
    key = evidence.tool_call_id or f"{evidence.tool}:{evidence.code}"
    kept = tuple(
        item
        for item in pending
        if (item.tool_call_id or f"{item.tool}:{item.code}") != key
    )
    return (*kept, evidence)


def _confirmed_with_delivery(
    evidence: FailureEvidence,
    previously_confirmed: frozenset[FailureArtifactRef],
    delivery_fact: DeliveryFact | None,
) -> frozenset[FailureArtifactRef]:
    if delivery_fact is None or not delivery_fact.confirmed:
        return previously_confirmed
    if evidence.code not in OUTPUT_BOUNDARY_REMEDIABLE_CODES:
        return previously_confirmed
    if not evidence.all_required_registered or evidence.required_count <= 0:
        return previously_confirmed
    refs = evidence.artifact_refs
    if len(refs) != evidence.required_count:
        return previously_confirmed
    matched = next((ref for ref in refs if _artifact_key(ref) == _delivery_key(delivery_fact)), None)
    if matched is None:
        return previously_confirmed
    return previously_confirmed | {matched}


def output_failure_fully_remediated(
    evidence: FailureEvidence | None,
    delivery_fact: DeliveryFact | None,
    previously_confirmed: frozenset[FailureArtifactRef] = frozenset(),
) -> bool:
    """Only complete, integrity-proven, all-required-registered output artifacts clear pending."""
    if evidence is None or delivery_fact is None or not delivery_fact.confirmed:
        return False
    if not _is_output_boundary_failure(evidence):
        return False
    if evidence.code not in OUTPUT_BOUNDARY_REMEDIABLE_CODES:
        return False
    if not evidence.all_required_registered or evidence.required_count <= 0:
        return False
    refs = evidence.artifact_refs
    if not refs or len(refs) != evidence.required_count:
        return False
    if len({_artifact_key(ref) for ref in refs}) != len(refs):
        return False
    if not any(_artifact_key(ref) == _delivery_key(delivery_fact) for ref in refs):
        return False
    confirmed = {
        _artifact_key(ref)
        for ref in _scoped_confirmed(evidence, previously_confirmed)
    }
    confirmed.add(_delivery_key(delivery_fact))
    return all(_artifact_key(ref) in confirmed for ref in refs)


def update_failure_state(
    state: FailureState,
    signal: FailureSignal | None,
    *,
    max_identical_failures: int,
) -> FailureState:
    """Ordinary failures and output obligations resolve independently."""
    if signal is None:
        return state
    if state.no_progress and state.last_failure is not None and is_hard_tool_failure(state.last_failure):
        return state
    if signal.external_started and (not signal.outcome_known or not signal.stop_confirmed):
        state = record_unverified_write(
            state,
            signal.write_targets,
            signal.write_operation_key,
            fallback_target=f"tool:{signal.tool}",
            source_call_id=signal.tool_call_id, retry_safety=signal.retry_safety,
        )
    evidence = _evidence(signal) if signal.business_status in FAILURE_STATUSES else None
    if evidence is not None and is_hard_tool_failure(evidence):
        ordinary, outputs, confirmed = _failure_obligations(state, evidence)
        return replace(
            state, last_failure=evidence, pending_ordinary_failure=ordinary,
            confirmed_deliveries=confirmed, pending_output_failures=outputs, no_progress=True,
            no_progress_trigger_call_id=signal.tool_call_id,
            no_progress_source_call_id=signal.source_call_id or signal.tool_call_id,
        )
    if signal.review_progress is not None:
        return _review_progress(state, signal, max_identical_failures=max_identical_failures)
    if evidence is None or signal.failure_layer == FailureLayer.NONE:
        if (
            signal.business_status in {BusinessStatus.SUCCEEDED, BusinessStatus.NOT_APPLICABLE}
            and signal.failure_layer == FailureLayer.NONE and signal.outcome_known
        ):
            return _resolve_success(state, signal)
        return state

    blocked, attempt_sources = _blocked_attempts(state, signal)
    return _count_failure(
        state,
        evidence,
        key=_failure_key(state, signal),
        max_identical_failures=max_identical_failures,
        source_call_id=signal.source_call_id,
        blocked_attempts=blocked,
        blocked_attempt_sources=attempt_sources,
    )


def _failure_key(state: FailureState, signal: FailureSignal) -> str:
    code = signal.error_code or "TOOL_FAILED"
    if code == "TOOL_RETRY_UNSAFE":
        # Repeating the exact denied operation counts against its original failure budget.
        source = state.pending_ordinary_failure
        if (source and signal.source_call_id == source.tool_call_id and signal.source_call_id
                and signal.attempt and not signal.read_scope
                and state.blocked_attempt_sources.get(signal.attempt) == signal.source_call_id):
            return f"{source.tool}:{source.code}:{source.failure_layer}"
        code = "TOOL_RETRY_BLOCKED"
    return f"{signal.tool}:{code}:{signal.failure_layer}"


def _blocked_attempts(state: FailureState, signal: FailureSignal) -> tuple[frozenset[str], Mapping[str, str]]:
    blocked, sources = state.blocked_attempts, state.blocked_attempt_sources
    attempt = signal.attempt
    if signal.read_scope is not None:
        # 读操作是查证通道：失败的查询本就应可重复（列表重试、result 轮询等待完成），
        # 重复查询不产生外部副作用。只有被命令审查明确拒绝的 scope 才进入
        # blocked_attempts（denied_read_attempt），其余读失败不锁尝试身份。
        if signal.security_disposition != SecurityDisposition.DENIED:
            return blocked, sources
        attempt = denied_read_attempt(signal.read_scope)
    elif signal.retryable or attempt is None:
        return blocked, sources
    if attempt not in sources and signal.tool_call_id:
        sources = {**sources, attempt: signal.tool_call_id}
    return blocked | {attempt}, sources


def _evidence(signal: FailureSignal) -> FailureEvidence:
    return FailureEvidence(
        tool=signal.tool,
        tool_call_id=signal.tool_call_id,
        status=signal.business_status,
        code=signal.error_code or "TOOL_FAILED",
        message=signal.message,
        failure_layer=signal.failure_layer,
        exit_code=signal.exit_code,
        retryable=signal.retryable,
        agent_disposition=signal.agent_disposition,
        retry_disposition=signal.retry_disposition,
        scope=signal.scope,
        sent=signal.sent,
        outcome_known=signal.outcome_known,
        evidence_status=signal.evidence_status,
        retry_after=signal.retry_after,
        security_disposition=signal.security_disposition,
        boundary_kind=signal.boundary_kind,
        stop_confirmed=signal.stop_confirmed,
        evidence_preview=signal.evidence_preview,
        action_owner=signal.action_owner,
        hint_known=signal.hint_known,
        write_targets=signal.write_targets,
        write_operation_key=signal.write_operation_key,
        occurred_at=signal.occurred_at,
        artifact_refs=signal.artifact_refs,
        required_count=signal.required_count,
        all_required_registered=signal.all_required_registered,
        registration_failures=signal.registration_failures,
    )


def _count_failure(
    state: FailureState,
    evidence: FailureEvidence,
    *,
    key: str,
    max_identical_failures: int,
    source_call_id: str = "",
    blocked_attempts: frozenset[str] | None = None,
    blocked_attempt_sources: Mapping[str, str] | None = None,
    force_no_progress: bool = False,
) -> FailureState:
    counts = dict(state.identical_failures)
    counts[key] = counts.get(key, 0) + 1
    no_progress = state.no_progress or force_no_progress or counts[key] >= max(
        MIN_IDENTICAL_FAILURES, max_identical_failures
    )
    blocked = blocked_attempts if blocked_attempts is not None else state.blocked_attempts
    sources = (
        blocked_attempt_sources
        if blocked_attempt_sources is not None
        else state.blocked_attempt_sources
    )
    ordinary, outputs, confirmed = _failure_obligations(state, evidence, key=key, source=source_call_id)
    trigger, source = state.no_progress_trigger_call_id, state.no_progress_source_call_id
    if no_progress and not state.no_progress:
        # Freeze the first trigger and its source, even if a gate has no unique source.
        trigger = evidence.tool_call_id
        source = source_call_id if evidence.code == "TOOL_RETRY_UNSAFE" else trigger
    return replace(
        state, last_failure=evidence, pending_ordinary_failure=ordinary,
        confirmed_deliveries=confirmed, pending_output_failures=outputs,
        identical_failures=counts, no_progress=no_progress,
        blocked_attempts=blocked, blocked_attempt_sources=sources,
        no_progress_trigger_call_id=trigger, no_progress_source_call_id=source,
    )


def _failure_obligations(
    state: FailureState, evidence: FailureEvidence, *, key: str = "", source: str = "",
) -> tuple[FailureEvidence | None, tuple[FailureEvidence, ...], frozenset[FailureArtifactRef]]:
    ordinary = state.pending_ordinary_failure
    outputs = state.pending_output_failures
    confirmed = state.confirmed_deliveries
    if _is_output_boundary_failure(evidence):
        outputs = _upsert_pending_output(outputs, evidence)
        if evidence.tool_call_id:
            confirmed = frozenset(ref for ref in confirmed if ref.tool_call_id != evidence.tool_call_id)
    elif not (
        evidence.code == "TOOL_RETRY_UNSAFE" and ordinary and source and ordinary.tool_call_id == source
        and key == f"{ordinary.tool}:{ordinary.code}:{ordinary.failure_layer}"
    ):
        ordinary = evidence
    return ordinary, outputs, confirmed


def _resolve_success(state: FailureState, signal: FailureSignal) -> FailureState:
    key = signal.write_operation_key
    if key and signal.stop_confirmed and state.unknown_write_operations.get(key) == signal.write_targets:
        state = clear_unverified_write(state, key)
    ordinary = state.pending_ordinary_failure
    if ordinary and (
        ordinary.tool == signal.tool
        or (key is not None and key == ordinary.write_operation_key)
        or ordinary.write_targets & signal.write_targets
    ):
        ordinary = None
    confirmed = state.confirmed_deliveries
    remaining: list[FailureEvidence] = []
    for obligation in state.pending_output_failures:
        confirmed = _confirmed_with_delivery(obligation, confirmed, signal.delivery_fact)
        if not output_failure_fully_remediated(obligation, signal.delivery_fact, state.confirmed_deliveries):
            remaining.append(obligation)
    return replace(
        state,
        identical_failures={
            name: count for name, count in state.identical_failures.items()
            if not name.startswith(signal.tool + ":")
        },
        pending_ordinary_failure=ordinary, confirmed_deliveries=confirmed,
        pending_output_failures=tuple(remaining),
    )


def _review_values(
    raw: tuple[str, int, int] | tuple[str, int, int, int, str],
) -> tuple[str, int, int, int, str]:
    if len(raw) == 3:
        draft, revision, errors = raw
        return draft, revision, errors, 0, ""
    draft, revision, errors, warnings, digest = raw
    return draft, revision, errors, warnings, digest


def _review_progress(
    state: FailureState, signal: FailureSignal, *, max_identical_failures: int,
) -> FailureState:
    assert signal.review_progress is not None
    draft, revision, errors, warnings, digest = _review_values(signal.review_progress)
    key = f"review:{draft}:NO_PROGRESS"
    current = (revision, errors, warnings, digest)
    previous = state.reviews.get(draft)
    if errors == 0:
        counts = dict(state.identical_failures)
        counts.pop(key, None)
        pending_ordinary = state.pending_ordinary_failure
        if pending_ordinary is not None and pending_ordinary.tool == signal.tool:
            pending_ordinary = None
        return replace(
            state,
            reviews={k: v for k, v in state.reviews.items() if k != draft},
            identical_failures=counts,
            pending_ordinary_failure=pending_ordinary,
        )
    if previous is None:
        counts = dict(state.identical_failures)
        counts.pop(key, None)
        pending_ordinary = state.pending_ordinary_failure
        if pending_ordinary is not None and pending_ordinary.tool == signal.tool:
            pending_ordinary = None
        return replace(
            state,
            reviews={
                **state.reviews,
                draft: ReviewState(last=current, best=(revision, errors)),
            },
            identical_failures=counts,
            pending_ordinary_failure=pending_ordinary,
        )
    if digest and previous.last == current:
        evidence = replace(_evidence(signal), code="SKILL_REVIEW_NO_PROGRESS")
        return _count_failure(
            state,
            evidence,
            key=key,
            max_identical_failures=max_identical_failures,
            force_no_progress=True,
        )
    if revision > previous.best[0] and errors < previous.best[1]:
        counts = dict(state.identical_failures)
        counts.pop(key, None)
        pending_ordinary = state.pending_ordinary_failure
        if pending_ordinary is not None and pending_ordinary.tool == signal.tool:
            pending_ordinary = None
        return replace(
            state,
            reviews={
                **state.reviews,
                draft: ReviewState(last=current, best=(revision, errors)),
            },
            identical_failures=counts,
            pending_ordinary_failure=pending_ordinary,
        )
    updated = replace(
        state,
        reviews={
            **state.reviews,
            draft: ReviewState(last=current, best=previous.best),
        },
    )
    evidence = replace(_evidence(signal), code="SKILL_REVIEW_NO_PROGRESS")
    return _count_failure(
        updated,
        evidence,
        key=key,
        max_identical_failures=max_identical_failures,
    )


__all__ = [
    "RETRY_GATE_BLOCKED_ATTEMPT",
    "RETRY_GATE_GUARDED",
    "RETRY_GATE_UNVERIFIED_WRITE",
    "FailureSignal",
    "OUTPUT_BOUNDARY_CODES",
    "OUTPUT_BOUNDARY_REMEDIABLE_CODES",
    "attempt_identity",
    "clear_unverified_write",
    "failure_scope",
    "has_unverified_write",
    "is_effectful",
    "output_failure_fully_remediated",
    "overlaps_unknown_write",
    "record_unverified_write",
    "unverified_write_sources",
    "update_failure_state",
]
