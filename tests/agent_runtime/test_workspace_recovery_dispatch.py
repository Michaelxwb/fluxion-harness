import uuid
from unittest.mock import AsyncMock

import pytest
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_runtime.application import executor
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_contracts import ResolvedAgent, ResolvedModel


@pytest.mark.parametrize("text,action", [
    ("只删 vulrep_work/pkg 里的三个 ZIP", "list"),
    ("重新统计用量", "recount"),
])
@pytest.mark.parametrize("epoch", [1, 2])
async def test_workspace_commands_on_claimed_runs(text, action, epoch, monkeypatch):
    context = executor.ExecutorRunContext("demo", uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    request = executor.ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="test"),
        model=ResolvedModel(id=uuid.uuid4(), revision=1, model_id="model", base_url="http://model.test"),
        input_text=text,
        input_message_id="current-message",
        run_context=context,
        is_cancel_requested=AsyncMock(return_value=False),
        checkpoint=RunnerCheckpoint(),
        execution_identity=ExecutionIdentity(context.tenant_id, context.run_id, "runtime", epoch),
    )
    parsed = []
    from muad_agent_runtime.application import workspace_conversation

    parse = workspace_conversation.parse_recovery

    def record_parse(value):
        parsed.append(value)
        return parse(value)

    monkeypatch.setattr(workspace_conversation, "parse_recovery", record_parse)
    if epoch == 1:
        result = await executor.default_executor_factory(request)
        assert isinstance(result, executor.WorkspaceRecoveryExecutor)
        assert result.action.action == action
        assert parsed == [text]
    else:
        class ModelPathReached(Exception):
            pass

        def model_path(*args):
            raise ModelPathReached

        monkeypatch.setattr(executor, "run_egress", model_path)
        with pytest.raises(ModelPathReached):
            await executor.default_executor_factory(request)
        assert parsed == []
