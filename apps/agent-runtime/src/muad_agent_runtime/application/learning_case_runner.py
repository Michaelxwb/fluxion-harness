"""Production CaseRunner: rebuild a replay request from the frozen Snapshot.

从 eval_case 的来源 Run 读取输入，从 RuntimeSnapshot 读取 agent 指令与模型定义；凭据由
注入的解析器按 API-09 实时提供，不落日志/报告。候选臂把经验正文作为参考经验注入，
基线臂不注入。判定优先看参考答案的 JSON 结构，否则看词法覆盖。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

import httpx
import sqlalchemy as sa
from muad_agent_core.memory.tokens import tokenize
from muad_agent_core.model import (
    ModelMessage,
    ModelRequest,
    ModelRole,
    OpenAICompatibleProvider,
    text_of,
)
from muad_logging import get_logger

from ..infrastructure.db import SessionFactory
from ..infrastructure.models.runtime import CanonicalEvent, EvalCase, RunRecord, UserMemory
from ..infrastructure.runtime_snapshot_store import RuntimeSnapshotStore, RuntimeSnapshotUnavailable
from .learning_replay import CaseOutcome

logger = get_logger(__name__)

#: (tenant_id, model) -> api_key；生产装配用 API-09 受信解析，测试注入固定值。
CredentialsResolver = Callable[[str, "object"], Awaitable[str]]
REFERENCE_COVERAGE = 0.8


@dataclass(frozen=True, slots=True)
class RunnerLimits:
    max_tokens: int = 512
    timeout_sec: float = 60.0


def _reference_answer(events: list[tuple[str, dict[str, object] | None]]) -> str:
    for event_type, payload in reversed(events):
        if event_type == "ASSISTANT_MESSAGE":
            text = payload.get("text") if isinstance(payload, dict) else None
            if isinstance(text, str) and text.strip():
                return text
    return ""


def judge_answer(reference: str, candidate: str) -> tuple[bool, str]:
    """参考答案优先按 JSON 结构比对，否则按内容 token 覆盖率。"""
    if not reference.strip():
        return False, "reference answer missing"
    try:
        expected = json.loads(reference)
    except (ValueError, TypeError):
        expected = None
    if isinstance(expected, dict):
        try:
            actual = json.loads(candidate)
        except (ValueError, TypeError):
            return False, "candidate is not JSON"
        if not isinstance(actual, dict):
            return False, "candidate JSON is not an object"
        missing = sorted(set(expected) - set(actual))
        if missing:
            return False, f"missing keys: {', '.join(missing)}"
        return True, ""
    wanted = tokenize(reference)
    if not wanted:
        return False, "reference answer has no tokens"
    coverage = len(wanted & tokenize(candidate)) / len(wanted)
    if coverage < REFERENCE_COVERAGE:
        return False, f"reference coverage {coverage:.2f} < {REFERENCE_COVERAGE}"
    return True, ""


class ProductionCaseRunner:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        resolve_credentials: CredentialsResolver,
        limits: RunnerLimits | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._factory = session_factory
        self._credentials = resolve_credentials
        self._limits = limits or RunnerLimits()
        self._transport = transport

    async def __call__(
        self, case: EvalCase, experience_key: str | None, experience_user_id: UUID | None
    ) -> CaseOutcome:
        async with self._factory() as session:
            run_row = (
                await session.execute(
                    sa.select(
                        RunRecord.id, RunRecord.tenant_id, RunRecord.snapshot_id, RunRecord.input_text
                    ).where(RunRecord.id == case.source_run_id)
                )
            ).mappings().first()
            if (
                run_row is None
                or run_row["tenant_id"] != case.tenant_id
                or run_row["snapshot_id"] is None
            ):
                return CaseOutcome(False, "source run or snapshot missing", 0, 0)
            run = RunRecord(
                id=run_row["id"],
                tenant_id=run_row["tenant_id"],
                snapshot_id=run_row["snapshot_id"],
                input_text=run_row["input_text"],
            )
            assert run.snapshot_id is not None
            try:
                snapshot = await RuntimeSnapshotStore(session).load_columns(
                    run.snapshot_id, run.tenant_id, ("model_json", "agent_json")
                )
            except RuntimeSnapshotUnavailable:
                return CaseOutcome(False, "source run or snapshot missing", 0, 0)
            if snapshot is None:
                return CaseOutcome(False, "source run or snapshot missing", 0, 0)
            events = [
                (event_type, payload)
                for event_type, payload in (
                    await session.execute(
                        sa.select(CanonicalEvent.event_type, CanonicalEvent.payload_json)
                        .where(
                            CanonicalEvent.tenant_id == case.tenant_id,
                            CanonicalEvent.run_id == run.id,
                            ((CanonicalEvent.is_deleted) == sa.false()),
                        )
                        .order_by(CanonicalEvent.seq)
                    )
                ).all()
            ]
            experience = None
            if experience_key is not None:
                row = (
                    await session.execute(
                        sa.select(UserMemory.content_json).where(
                            UserMemory.tenant_id == case.tenant_id,
                            UserMemory.user_id == experience_user_id,
                            UserMemory.memory_key == experience_key,
                            ((UserMemory.is_deleted) == sa.false()),
                        )
                    )
                ).first()
                if row is not None and isinstance(row[0], dict):
                    value = row[0].get("value")
                    experience = value if isinstance(value, str) else None
            model = snapshot["model_json"]
            agent = snapshot["agent_json"]
        reference = _reference_answer(events)
        instructions = agent.get("instructions", "") if isinstance(agent, dict) else ""
        model_id = model.get("model_id") if isinstance(model, dict) else None
        base_url = model.get("base_url") if isinstance(model, dict) else None
        if not isinstance(model_id, str) or not isinstance(base_url, str):
            return CaseOutcome(False, "snapshot model incomplete", case.item_count, 0)
        api_key = await self._credentials(case.tenant_id, model)
        system = instructions
        if experience:
            system = f"{system}\n\n参考经验（已验证）：{experience}"
        provider = OpenAICompatibleProvider(
            base_url=base_url,
            model=model_id,
            api_key=api_key,
            timeout_sec=self._limits.timeout_sec,
            transport=self._transport,
        )
        try:
            response = await provider.complete(
                ModelRequest(
                    model_id=model_id,
                    messages=(
                        ModelMessage(role=ModelRole.SYSTEM, content=system),
                        ModelMessage(role=ModelRole.USER, content=run.input_text),
                    ),
                    max_tokens=self._limits.max_tokens,
                    timeout_sec=self._limits.timeout_sec,
                )
            )
        finally:
            await provider.aclose()
        passed, reason = judge_answer(reference, text_of(response.content))
        return CaseOutcome(passed, reason, case.item_count, case.item_count if passed else 0)


def database_credentials_resolver(factory: SessionFactory) -> CredentialsResolver:
    """按冻结 Snapshot 的 base_url 从 Owner 表实时取模型 Key；不写日志/报告。"""

    async def resolve(tenant_id: str, model: object) -> str:
        base_url = model.get("base_url") if isinstance(model, dict) else None
        async with factory() as session:
            key = await session.scalar(
                sa.text(
                    "SELECT api_key FROM control.model_credential"
                    " WHERE tenant_id=:tenant AND base_url=:base_url"
                    "   AND enabled=true AND is_deleted=false"
                    " ORDER BY revision DESC LIMIT 1"
                ),
                {"tenant": tenant_id, "base_url": base_url},
            )
        if not key:
            raise RuntimeError("model credential not found for snapshot base_url")
        return str(key)

    return resolve
