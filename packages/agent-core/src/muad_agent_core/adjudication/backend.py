"""可插拔审核后端接口：Protocol + 工厂，与具体实现形态（MCP/core/so）无关。"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .contracts import AdjudicationRequest, AdjudicationVerdict


@runtime_checkable
class AdjudicationBackend(Protocol):
    """审核后端。任何形态（进程内函数 / 子进程 / 网络 MCP）只需满足此协议即可接入。

    实现约定：尽量返回合法裁决；异常/超时由上层 policy 按 `on_unavailable` 兜底。
    `raw_ref` 由各实现自填 `adjudicator_ref`（`<后端类型>:<标识>@<版本>`），不得含密钥。

    注意：`adjudicator_ref` 是**实现约定属性**而非 Protocol 成员——runtime_checkable 的
    isinstance 只接受方法成员，声明为数据成员会让 isinstance 抛 TypeError。装配处通过
    `backend_adjudicator_ref()` 读取，缺省回落类名。
    """

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict: ...


def backend_adjudicator_ref(backend: AdjudicationBackend) -> str:
    """读取后端的审核方标识；实现未提供时回落类名，保证进程不因缺属性崩。"""
    ref = getattr(backend, "adjudicator_ref", "")
    return ref if isinstance(ref, str) and ref else type(backend).__name__


def build_backend(settings: Any, snapshot: Any) -> AdjudicationBackend | None:
    """按配置选择后端实现。

    TASK-001 只提供工厂骨架：尚未接入任何具体后端时返回 None，由 policy fail-closed。
    TASK-003 在此按 `capabilities` role 解析出 `McpAdjudicationBackend`。
    """
    del settings, snapshot
    return None
