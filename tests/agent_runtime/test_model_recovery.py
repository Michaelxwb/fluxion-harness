"""[S-06][E-06] Model Recovery 与逐 attempt 审计（真实 PostgreSQL model_invocation_audit）。"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from muad_agent_core.agent import AgentPolicy, AgentRunner, AgentRunRequest, RunnerCancelled, RunnerModelError
from muad_agent_core.model import (
    ModelRequest,
    ModelResponse,
)
from muad_agent_core.model.errors import ProviderRateLimited
from muad_agent_core.tools import ToolRegistry
from muad_agent_runtime.application.executor import AuditedModelProvider
from muad_agent_runtime.infrastructure.audit_writer import RuntimeAuditWriter
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Conversation,
    ModelInvocationAudit,
)

TENANT = f"rec-{uuid.uuid4()}"
RUN_ID = uuid.uuid4()
CONV_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
async def _seed_and_cleanup():
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=CONV_ID,
                tenant_id=TENANT,
                user_id=uuid.uuid4(),
                agent_id=uuid.uuid4(),
                status="ACTIVE",
                last_seq=0,
            )
        )
    yield
    async with get_session_factory()() as session:
        await session.execute(
            ModelInvocationAudit.__table__.delete().where(
                ModelInvocationAudit.tenant_id == TENANT
            )
        )
        await session.commit()


class RetryThenSuccessProvider:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self.calls <= self.failures:
            raise ProviderRateLimited("rate limited", retry_after=0.01)
        return ModelResponse(content="ok", finish_reason="stop", input_tokens=1, output_tokens=1)


def _writer() -> RuntimeAuditWriter:
    return RuntimeAuditWriter(
        tenant_id=TENANT,
        run_id=RUN_ID,
        task_id=None,
        conversation_id=CONV_ID,
        user_id=uuid.uuid4(),
        session_factory=get_session_factory,
    )


def _runner(provider: RetryThenSuccessProvider) -> AgentRunner:
    return AgentRunner(
        provider=AuditedModelProvider(provider, _writer(), model="gpt-4o-mini"),
        registry=ToolRegistry(),
    )


def _request(retries: int) -> AgentRunRequest:
    return AgentRunRequest(
        model_id="gpt-4o-mini", instructions="", policy=AgentPolicy(max_model_retries=retries),
    )


async def _audits() -> list[ModelInvocationAudit]:
    async with get_session_factory()() as session:
        return list(await session.scalars(
            sa.select(ModelInvocationAudit)
            .where(ModelInvocationAudit.tenant_id == TENANT)
            .order_by(ModelInvocationAudit.attempt)
        ))


async def test_s06_rate_limited_then_success_records_attempts() -> None:
    provider = RetryThenSuccessProvider(failures=1)
    result = await _runner(provider).run(_request(3))
    assert result.final_text == "ok" and provider.calls == 2
    rows = await _audits()
    assert [(r.attempt, r.status, r.retry_reason) for r in rows] == [
        (0, "RETRY", "RATE_LIMITED"), (1, "OK", None),
    ]
    assert rows[0].id != rows[1].id


async def test_e06_exhausted_retries_fail_with_unavailable() -> None:
    provider = RetryThenSuccessProvider(failures=10)
    with pytest.raises(RunnerModelError, match="retries exhausted"):
        await _runner(provider).run(_request(2))
    assert provider.calls == 3
    rows = await _audits()
    assert [row.attempt for row in rows] == [0, 1, 2]
    assert all(row.status == "RETRY" and row.retry_reason == "RATE_LIMITED" for row in rows)


async def test_e06_cancel_stops_backoff() -> None:
    provider = RetryThenSuccessProvider(failures=10)
    with pytest.raises(RunnerCancelled):
        await _runner(provider).run(_request(5), is_cancelled=lambda: True)
    assert provider.calls == 0 and not await _audits()
