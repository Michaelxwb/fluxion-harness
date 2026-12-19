"""The agent-owned message catalog is the single source of user-visible copy."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from muad_agent_core.failures import failure_hint
from muad_agent_core.messages import AgentMessageCatalog, agent_message
from muad_contracts.agent_error import AgentErrorEnvelope
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
RENDER = (
    ROOT
    / "apps/agent-runtime/src/muad_agent_runtime/application/finalization/render.py"
)
FAILURES = ROOT / "packages/agent-core/src/muad_agent_core/failures.py"
CATALOG = ROOT / "config/agent-messages.yaml"
SKILL_SCRIPTS = ROOT / "skills/daily-duty-report-mssp-local/scripts"


def _render_keys() -> set[str]:
    tree = ast.parse(RENDER.read_text(encoding="utf-8"))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id != "_msg" or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            keys.add(first.value)
    return keys


def test_catalog_is_loaded_and_every_entry_has_both_locales() -> None:
    catalog = AgentMessageCatalog(CATALOG)
    assert catalog.keys()
    for key in catalog.keys():
        assert agent_message(key, "zh-CN").strip(), key
        assert agent_message(key, "en-US").strip(), key


def test_placeholders_match_across_locales() -> None:
    catalog = AgentMessageCatalog(CATALOG)
    placeholders = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
    for key in catalog.keys():
        zh = placeholders.findall(agent_message(key, "zh-CN"))
        en = placeholders.findall(agent_message(key, "en-US"))
        assert set(zh) == set(en), key


def test_every_render_message_key_is_catalogued() -> None:
    catalog = AgentMessageCatalog(CATALOG)
    missing = sorted(key for key in _render_keys() if key not in catalog.keys())
    assert missing == []


def test_skill_message_keys_are_catalogued() -> None:
    keys: set[str] = set()
    for path in SKILL_SCRIPTS.glob("*.py"):
        keys.update(re.findall(r'message_key="([^"]+)"', path.read_text(encoding="utf-8")))
    catalog = AgentMessageCatalog(CATALOG)
    assert keys
    assert sorted(keys - catalog.keys()) == []


def test_every_static_failure_hint_key_is_catalogued() -> None:
    tree = ast.parse(FAILURES.read_text(encoding="utf-8"))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id != "_Hint" or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if first.value.startswith("failure."):
                keys.add(first.value)
    catalog = AgentMessageCatalog(CATALOG)
    missing = sorted(
        key for key in keys
        if f"{key}.title" not in catalog.keys() or f"{key}.next" not in catalog.keys()
    )
    assert missing == []


def test_normalized_error_contract_keeps_platform_detail_optional() -> None:
    envelope = AgentErrorEnvelope.model_validate({
        "code": "SKILL_EXECUTION_FAILED",
        "message": "平台取数失败",
        "platform": {"code": 9002, "message": None},
    })
    assert envelope.platform is not None and envelope.platform.code == 9002
    assert envelope.platform.message is None
    with pytest.raises(ValidationError):
        AgentErrorEnvelope.model_validate({"message": "missing code"})


def test_run_shutdown_hint_names_the_platform_restart() -> None:
    zh = failure_hint("RUN_SHUTDOWN", locale="zh-CN")
    en = failure_hint("RUN_SHUTDOWN", locale="en-US")
    assert zh.known and en.known
    assert "重启" in zh.title and "不需要修改参数" in zh.next_step
    assert "restart" in en.title.lower() and "without changing" in en.next_step.lower()


def test_unknown_message_key_falls_back() -> None:
    text = agent_message("finalization.key_that_does_not_exist", "en-US")
    assert text == "The message is unavailable."


@pytest.mark.parametrize(
    "code",
    [
        "PLATFORM_AUTH_REJECTED",
        "COMMON_VALIDATION_ERROR",
        "RUN_BUDGET_EXCEEDED",
        "RUN_SHUTDOWN",
        "SCHEDULE_TIMEZONE_REQUIRED",
        "TOOL_FAILED",
    ],
)
def test_failure_hints_are_catalogued_in_both_locales(code: str) -> None:
    zh = failure_hint(code, locale="zh-CN", tool="execute")
    en = failure_hint(code, locale="en-US", tool="execute")
    assert zh.title.strip() and zh.next_step.strip()
    assert en.title.strip() and en.next_step.strip()
    assert zh.title != en.title
