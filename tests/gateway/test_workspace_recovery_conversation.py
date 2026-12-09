import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from muad_api import AppError
from muad_agent_runtime.application.workspace_conversation import parse_recovery, reply_text
from muad_im_gateway.application.webchat_service import WebchatResourceService


@pytest.mark.unit
def test_only_specific_current_manifest_is_a_confirmation():
    assert parse_recovery("帮我清理工作区").action == "list"
    assert parse_recovery("请重新统计用量").action == "recount"
    selection = parse_recovery("只删 vulrep_work/pkg 里的三个 ZIP")
    assert selection.directory == "vulrep_work/pkg" and selection.select_zip
    plan = uuid.uuid4()
    assert parse_recovery(f"确认清理 {plan}").plan_id == plan
    assert parse_recovery("确认") is None
    assert parse_recovery(f"说明中提到确认清理 {plan}") is None
    response = reply_text({"status": "deleted", "results": {"pkg/a": "deleted"}, "usage_pending": True})
    assert "已删除" in response and "重新统计用量" in response


@pytest.mark.asyncio
async def test_forwarded_workspace_link_requires_current_agent_grant():
    user, agent, entry, conversation = (uuid.uuid4() for _ in range(4))
    runtime = AsyncMock()
    runtime.resolve_conversation_scope.return_value = {
        "conversation_id": str(conversation), "agent_id": str(agent), "entry_id": str(entry),
    }
    service = WebchatResourceService(runtime=runtime, entries=SimpleNamespace(items=[]), tenant_id="demo")
    identity = SimpleNamespace(principal=SimpleNamespace(platform_user_id=user), agents=[])
    with pytest.raises(AppError):
        await service.workspace_action(identity, conversation, {"action": "recount"})
    runtime.workspace_action.assert_not_awaited()
    identity.agents = [SimpleNamespace(agent_id=agent)]
    await service.workspace_action(identity, conversation, {"action": "recount"})
    runtime.workspace_action.assert_awaited_once_with(
        conversation, {"action": "recount"}, tenant_id="demo", user_id=user,
    )
