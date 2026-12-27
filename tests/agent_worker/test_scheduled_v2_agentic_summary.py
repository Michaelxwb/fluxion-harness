"""[FEAT-02] Worker 摘要目标装配与压缩降级。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from muad_agent_core.context.compactor import fit_history
from muad_agent_core.context.plan import ContextPlan, render_context
from muad_agent_core.model import ModelMessage, ModelProvider, ModelRequest, ModelResponse, ModelRole
from muad_agent_worker.application.agentic import compaction as compaction_module
from muad_agent_worker.application.agentic import run as run_module
from muad_agent_worker.application.agentic.model import ModelTarget
from muad_agent_worker.application.agentic.run import _compaction_ports
from muad_agent_worker.metrics import CONTEXT_COMPACTION_METRIC
from muad_contracts import (
    ScheduleMode,
    SnapshotAgent,
    SnapshotBudget,
    SnapshotModel,
    TaskExecutionSnapshotV4,
)

from tests.kernel_adapter_contract import MODEL_PARAM_CASES, ScriptedModelProvider, text_reply

MAIN_MODEL_ID = uuid.uuid4()
MAIN_DEPLOYMENT_ID = uuid.uuid4()
SUMMARY_MODEL_ID = uuid.uuid4()
SUMMARY_DEPLOYMENT_ID = uuid.uuid4()
SUMMARY_CREDENTIAL_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()


def _summary_snapshot(*, malformed: bool = False) -> dict[str, Any]:
    if malformed:
        return {"id": str(SUMMARY_MODEL_ID), "revision": 1, "model_id": "legacy-summary"}
    return {
        "id": str(SUMMARY_MODEL_ID),
        "revision": 2,
        "deployment_id": str(SUMMARY_DEPLOYMENT_ID),
        "model_json": {
            "model_id": "summary-model",
            "protocol": "OPENAI",
            "params": {"max_tokens": 128},
            "base_url": "https://summary.example.com/v1",
        },
        "pool_members": [
            {
                "deployment_id": str(SUMMARY_DEPLOYMENT_ID),
                "credential_id": str(SUMMARY_CREDENTIAL_ID),
                "key": "primary",
                "weight": 1,
                "revision": 8,
            }
        ],
        "summary_model": None,
    }


def _frozen(*, malformed_summary: bool = False, budget: int = 1) -> Any:
    snapshot = TaskExecutionSnapshotV4(
        mode=ScheduleMode.AGENTIC,
        agent=SnapshotAgent(
            id=AGENT_ID,
            key="agent",
            revision=1,
            instructions="instructions",
            runtime_config={},
        ),
        model=SnapshotModel(
            id=MAIN_MODEL_ID,
            revision=1,
            deployment_id=MAIN_DEPLOYMENT_ID,
            model_json={
                "model_id": "main-model",
                "protocol": "OPENAI",
                "params": {},
                "base_url": "https://main.example.com/v1",
            },
            pool_members=[
                {
                    "deployment_id": str(MAIN_DEPLOYMENT_ID),
                    "credential_id": str(uuid.uuid4()),
                    "key": "primary",
                    "weight": 1,
                    "revision": 3,
                }
            ],
            summary_model=_summary_snapshot(malformed=malformed_summary),
        ),
        policy={
            "compaction": {
                "history_budget_tokens": budget,
                "tool_result": {"persist_threshold_bytes": 8192},
                "summary": {"enabled": True, "model_ref": str(SUMMARY_MODEL_ID)},
            }
        },
        budget=SnapshotBudget(deadline_at=datetime.now(UTC) + timedelta(hours=1)),
    )
    return SimpleNamespace(
        snapshot=snapshot,
        tenant_id="tenant",
        execution_id=uuid.uuid4(),
    )


class _Pool:
    def __init__(self, provider: ModelProvider | None) -> None:
        self._provider = provider
        self.targets: list[ModelTarget] = []

    async def provider(self, target: ModelTarget) -> ModelProvider:
        assert self._provider is not None
        self.targets.append(target)
        return self._provider


class _Provider:
    def __init__(self, *, content: str | None = None, fail: bool = False) -> None:
        self.content, self.fail = content, fail
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self.fail:
            raise RuntimeError("summary down")
        assert self.content is not None
        return ModelResponse(content=self.content, finish_reason="stop")


class _Artifacts:
    def __init__(self) -> None:
        self.writes = 0

    async def write(self, **_kwargs: Any) -> None:
        self.writes += 1


def _summary_payload() -> str:
    return json.dumps(
        {
            "user_goal": "整理报告",
            "constraints": ["中文"],
            "progress": ["已取数"],
            "open_items": [],
            "artifacts": [],
        }
    )


def _plan() -> ContextPlan:
    groups = []
    for index in range(1, 4):
        groups.append(
            (
                ModelMessage(
                    role=ModelRole.USER if index % 2 else ModelRole.ASSISTANT,
                    content=f"old-{index}",
                    source_event_seq=index,
                ),
            )
        )
    current = ModelMessage(
        role=ModelRole.USER,
        content="current",
        message_id="current",
        source_event_seq=99,
    )
    return ContextPlan(
        prefix=(ModelMessage(role=ModelRole.SYSTEM, content="system"),),
        pinned=((current,),),
        older=tuple(groups),
        working=(),
        covered_seq=0,
        material_end_seq=3,
        head_end_seq=2,
        earlier_records=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("params", "limit"), [(p, n) for p, _, n in MODEL_PARAM_CASES])
async def test_complete_frozen_summary_target_is_actually_used(
    params: dict[str, object], limit: int | None,
) -> None:
    provider = ScriptedModelProvider([text_reply(_summary_payload())])
    pool = _Pool(provider)
    artifacts = _Artifacts()
    frozen = _frozen()
    frozen.snapshot.model.summary_model["model_json"]["params"] = params
    target = ModelTarget.summary_from_snapshot(frozen.snapshot.model)
    compactor, writer = _compaction_ports(frozen, SimpleNamespace(artifacts=artifacts), pool, target)
    assert writer is not None and not pool.targets

    outbound = render_context(await compactor.compact_plan(_plan()))

    request, = provider.requests
    assert request.max_tokens == limit and request.temperature is None and not request.params
    assert artifacts.writes == 1
    assert len(pool.targets) == 1
    target = pool.targets[0]
    assert target.model_id == SUMMARY_MODEL_ID
    assert target.model_name == "summary-model"
    assert target.members[0].revision == 8
    assert any(message.content.startswith("[历史摘要]") for message in outbound)


def _observe_degradation(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType,
) -> tuple[list[str], list[tuple[str, str, dict[str, str]]]]:
    warnings: list[str] = []
    outcomes: list[tuple[str, str, dict[str, str]]] = []

    def record(metric: str, status: str, labels: dict[str, str] | None = None) -> None:
        outcomes.append((metric, status, dict(labels or {})))

    monkeypatch.setattr(module.logger, "warning", lambda event, **_kwargs: warnings.append(event))
    monkeypatch.setattr(module, "record_outcome", record)
    return warnings, outcomes


@pytest.mark.asyncio
async def test_unparseable_existing_summary_snapshot_degrades_visibly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings, outcomes = _observe_degradation(monkeypatch, run_module)
    frozen = _frozen(malformed_summary=True, budget=100_000)
    artifacts = _Artifacts()
    target = ModelTarget.summary_from_snapshot(frozen.snapshot.model)
    assert target is None
    compactor, _ = _compaction_ports(frozen, SimpleNamespace(artifacts=artifacts), _Pool(None), target)

    plan = _plan()
    compacted = await compactor.compact_plan(plan)

    assert warnings == ["agentic_summary_target_unavailable"]
    assert outcomes == [(CONTEXT_COMPACTION_METRIC, "SKIPPED", {"layer": "summary"})]
    assert artifacts.writes == 0
    assert render_context(compacted) == render_context(plan)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "warning", "status"),
    [
        (_Provider(fail=True), "agentic_summary_call_failed", "REJECTED"),
        (_Provider(content="not json"), "agentic_summary_rejected", "FAILED"),
    ],
)
async def test_runtime_summary_failure_degrades_with_visible_metrics(
    monkeypatch: pytest.MonkeyPatch,
    provider: _Provider,
    warning: str,
    status: str,
) -> None:
    warnings, outcomes = _observe_degradation(monkeypatch, compaction_module)
    frozen = _frozen(budget=1)
    artifacts = _Artifacts()
    target = ModelTarget.summary_from_snapshot(frozen.snapshot.model)
    compactor, _ = _compaction_ports(frozen, SimpleNamespace(artifacts=artifacts), _Pool(provider), target)
    original = _plan()

    compacted = await compactor.compact_plan(original)

    assert provider.calls == 1
    assert warning in warnings
    assert (CONTEXT_COMPACTION_METRIC, status, {"layer": "summary"}) in outcomes
    assert artifacts.writes == 0
    outbound = render_context(compacted)
    assert outbound
    assert not any(message.content.startswith("[历史摘要]") for message in outbound)
    assert any(message.content == "current" for message in outbound)
    expected, _ = fit_history(original, budget_tokens=1)
    assert compacted == expected and original == _plan()
