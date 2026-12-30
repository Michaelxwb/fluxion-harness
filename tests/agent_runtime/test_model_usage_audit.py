import uuid

import httpx
import pytest
from muad_agent_core.model import ModelRequest, OpenAICompatibleProvider
from muad_agent_runtime.application.executor import AuditedModelProvider
from muad_agent_runtime.infrastructure.audit_writer import RuntimeAuditWriter
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import ModelInvocationAudit
from sqlalchemy import select


@pytest.mark.parametrize("streaming", [False, True])
async def test_usage_persists_once(streaming: bool) -> None:
    run = uuid.uuid4()
    writer = RuntimeAuditWriter(
        tenant_id="usage",
        run_id=run,
        conversation_id=uuid.uuid4(),
        task_id=None,
        user_id=uuid.uuid4(),
        session_factory=get_session_factory,
    )

    def reply(request: httpx.Request) -> httpx.Response:
        if streaming:
            chunk = 'data: {"choices":[],"usage":{"prompt_tokens":31,"prompt_cache_hit_tokens":0}}\n\n'
            return httpx.Response(
                200, text=chunk * 2 + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 31, "prompt_tokens_details": {"cached_tokens": 0}},
            },
        )

    async def delta(text: str) -> None:
        assert text

    inner = OpenAICompatibleProvider(
        base_url="https://model.test", model="test", api_key=None, transport=httpx.MockTransport(reply)
    )
    provider = AuditedModelProvider(inner, writer, model="test")
    request = ModelRequest(model_id="test", messages=())
    if streaming:
        await provider.stream(request, delta)
    else:
        await provider.complete(request)
    await provider.aclose()
    async with get_session_factory()() as session:
        row = (await session.scalars(select(ModelInvocationAudit).filter_by(run_id=run))).one()
        assert (row.input_tokens, row.output_tokens, row.cached_tokens, row.dispatched) == (31, None, 0, True)
