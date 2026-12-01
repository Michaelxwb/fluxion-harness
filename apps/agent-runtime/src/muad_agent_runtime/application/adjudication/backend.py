"""可插拔审核后端接口：Protocol + 工厂，与具体实现形态（MCP/core/so）无关。"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .contracts import AdjudicationRequest, AdjudicationVerdict


@runtime_checkable
class AdjudicationBackend(Protocol):
    """审核后端。任何形态（进程内函数 / 子进程 / 网络 MCP）只需满足此协议即可接入。

    实现约定：尽量返回合法裁决；异常/超时由上层 policy 按 `on_unavailable` 兜底。
    `raw_ref` 由各实现自填 `adjudicator_ref`（`<后端类型>:<标识>@<版本>`），不得含密钥。
    """

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict: ...


def build_backend(settings: Any, snapshot: Any) -> AdjudicationBackend | None:
    """按配置选择后端实现。

    TASK-001 只提供工厂骨架：尚未接入任何具体后端时返回 None，由 policy fail-closed。
    TASK-003 在此按 `capabilities` role 解析出 `McpAdjudicationBackend`。
    """
    del settings, snapshot
    return None
