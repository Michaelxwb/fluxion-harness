"""F1/F3：runtime 冻结点与执行期都走 resolver/validate，不再直接 from_env。"""

from __future__ import annotations

import inspect

import pytest
from muad_agent_core.adjudication import AdjudicationConfigResolver
from muad_agent_core.adjudication.settings import AdjudicationConfigError
from muad_agent_runtime.application import executor as executor_module
from muad_agent_runtime.application import run_service as run_service_module


def test_resolver_rejects_invalid_domain_mode() -> None:
    """非法域档位在解析阶段就失败，而不是运行期才暴露。"""
    with pytest.raises(AdjudicationConfigError):
        AdjudicationConfigResolver.resolve({"mode_chat": "HIGH_RISK_ONLY"})


def test_executor_validates_frozen_settings_inline() -> None:
    """冻结段来自快照、没经 resolver，执行期必须补一次 validate。"""
    assert "settings.validate()" in inspect.getsource(executor_module)


def test_runtime_never_calls_from_env_directly() -> None:
    """回归守卫：冻结点和执行期都改走 resolver，防止又退回裸 from_env。"""
    for module in (run_service_module, executor_module):
        assert "AdjudicationSettings.from_env()" not in inspect.getsource(module)
