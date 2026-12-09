import json
from pathlib import Path

import pytest

ROOT = Path("apps/console-platform/frontend/src")
pytestmark = pytest.mark.contract


def test_both_locales_distinguish_deletion_from_recovery():
    for locale in ("zh-CN", "en-US"):
        labels = json.loads((ROOT / "locales" / f"{locale}.json").read_text(encoding="utf-8"))
        for key in ("deleted", "pending", "recount", "retry", "user_size", "workspace_size",
                    "workspace_files", "user_files", "changed", "absent", "unavailable"):
            assert labels[f"chat.space.{key}"]
        assert labels["chat.space.pending"] != labels["chat.space.deleted"]


def test_page_uses_shared_service_and_server_quota_verdict():
    module = ROOT / "modules/webchat"
    service = (module / "services/workspaceRecovery.ts").read_text(encoding="utf-8")
    view = (module / "components/WorkspaceRecovery.tsx").read_text(encoding="utf-8")
    page = (module / "ChatPage.tsx").read_text(encoding="utf-8")
    assert "report?.reason === null" in service
    assert "canRetry(report)" in view
    assert "plan_id: plan?.plan_id" in view
    assert "generation.current" in view
    assert "workspaceConversation" in page and "<WorkspaceRecovery" in page
