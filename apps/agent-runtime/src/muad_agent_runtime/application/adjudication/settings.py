"""审核开关与降级矩阵（design §3.2.5）：纯函数，无 I/O，便于单测与快照冻结。

三个开关随 Run 快照冻结（只影响新 Run）：
- `adjudication_mode`：ENFORCE（默认）/ OBSERVE / OFF；
- `on_unavailable`：FAIL_CLOSED（默认）/ REQUIRE_HUMAN / FAIL_OPEN；
- 部署级总开关：关闭时 Policy no-op（代码级回滚兜底）。

`settle()` 把 (mode, on_unavailable, 后端结局) 收敛为 `AdjudicationAction`，由 policy 执行。
后端结局用 `BackendOutcome`：allow/block/review/unavailable（拿不到裁决即 unavailable）。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class AdjudicationBackendKind(StrEnum):
    """审核后端装配形态：**互斥**，只装配一种。"""

    MCP = "mcp"  # 外部 MCP 服务器（生产默认）
    BUILTIN = "builtin"  # 进程内函数（验证/兜底）
    SO = "so"  # 原生 .so 库（ctypes，主流程可选）


class AdjudicationMode(StrEnum):
    ENFORCE = "ENFORCE"
    OBSERVE = "OBSERVE"
    OFF = "OFF"


class OnUnavailable(StrEnum):
    FAIL_CLOSED = "FAIL_CLOSED"
    REQUIRE_HUMAN = "REQUIRE_HUMAN"
    FAIL_OPEN = "FAIL_OPEN"


class AdjudicationAction(StrEnum):
    """policy 可执行的裁决动作。"""

    EXECUTE = "EXECUTE"  # allow，正常执行
    BLOCK = "BLOCK"  # block，拦截
    REVIEW = "REVIEW"  # review，转人工卡
    FAIL_CLOSED = "FAIL_CLOSED"  # 后端不可用且 fail-closed
    EXECUTE_UNREVIEWED = "EXECUTE_UNREVIEWED"  # 放行但"未审核"（OFF/OBSERVE/FAIL_OPEN）


class BackendOutcome(StrEnum):
    ALLOW = "allow"
    BLOCK = "block"
    REVIEW = "review"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class AdjudicationSettings:
    mode: AdjudicationMode = AdjudicationMode.ENFORCE
    on_unavailable: OnUnavailable = OnUnavailable.FAIL_CLOSED
    #: 部署级总开关：False 时 Policy no-op（不审核、直接执行）——代码级回滚兜底。
    enabled: bool = True
    #: 后端装配形态（互斥，只装配一种）。
    backend: AdjudicationBackendKind = AdjudicationBackendKind.MCP
    #: `backend=so` 时的 .so 绝对路径（空则视为未配置 → 该命令按 unavailable 收敛）。
    so_path: str = ""

    @classmethod
    def parse(cls, raw: object) -> AdjudicationSettings:
        """从快照/设置的松散字典解析，非法值回落到最严默认（ENFORCE + FAIL_CLOSED）。"""
        if not isinstance(raw, dict):
            return cls()
        mode = _coerce(AdjudicationMode, raw.get("adjudication_mode"), AdjudicationMode.ENFORCE)
        on_unavail = _coerce(
            OnUnavailable, raw.get("on_unavailable"), OnUnavailable.FAIL_CLOSED
        )
        enabled = raw.get("enabled", True)
        backend = _coerce(
            AdjudicationBackendKind, raw.get("adjudication_backend"), AdjudicationBackendKind.MCP
        )
        so_path = raw.get("adjudication_so_path")
        return cls(
            mode=mode,
            on_unavailable=on_unavail,
            enabled=bool(enabled),
            backend=backend,
            so_path=so_path if isinstance(so_path, str) else "",
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AdjudicationSettings:
        """从环境变量解析（部署级默认；请求未携带冻结设置时使用）。

        键：`MUAD_ADJUDICATION_BACKEND`(mcp|builtin|so)、`MUAD_ADJUDICATION_SO_PATH`、
        `MUAD_ADJUDICATION_MODE`、`MUAD_ADJUDICATION_ON_UNAVAILABLE`、`MUAD_ADJUDICATION_ENABLED`。
        兼容旧开关 `MUAD_ADJUDICATION_VERIFY_BUILTIN=1`（未显式指定 backend 时等价 builtin）。
        """
        source = os.environ if env is None else env
        backend = _coerce(
            AdjudicationBackendKind,
            source.get("MUAD_ADJUDICATION_BACKEND"),
            AdjudicationBackendKind.MCP,
        )
        if "MUAD_ADJUDICATION_BACKEND" not in source and _truthy(
            source.get("MUAD_ADJUDICATION_VERIFY_BUILTIN")
        ):
            backend = AdjudicationBackendKind.BUILTIN
        mode = _coerce(
            AdjudicationMode, source.get("MUAD_ADJUDICATION_MODE"), AdjudicationMode.ENFORCE
        )
        on_unavail = _coerce(
            OnUnavailable, source.get("MUAD_ADJUDICATION_ON_UNAVAILABLE"), OnUnavailable.FAIL_CLOSED
        )
        return cls(
            mode=mode,
            on_unavailable=on_unavail,
            enabled=_truthy(source.get("MUAD_ADJUDICATION_ENABLED", "1")),
            backend=backend,
            so_path=source.get("MUAD_ADJUDICATION_SO_PATH", "") or "",
        )


def _truthy(value: object) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"} if value is not None else False


def _coerce[E: StrEnum](enum_type: type[E], value: object, default: E) -> E:
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError:
            return default
    return default


def settle(settings: AdjudicationSettings, outcome: BackendOutcome) -> AdjudicationAction:
    """降级矩阵：把 (mode, on_unavailable, 后端结局) 收敛为单一动作。"""
    if not settings.enabled:
        return AdjudicationAction.EXECUTE_UNREVIEWED
    if settings.mode is AdjudicationMode.OFF:
        # 不调审核，直接执行 + 未审核标记；on_unavailable 无意义。
        return AdjudicationAction.EXECUTE_UNREVIEWED
    if settings.mode is AdjudicationMode.OBSERVE:
        # 只审不拦：无论 allow/block/review/unavailable 一律放行 + 未审核/高危审计。
        if outcome is BackendOutcome.ALLOW:
            return AdjudicationAction.EXECUTE
        return AdjudicationAction.EXECUTE_UNREVIEWED
    # ENFORCE
    if outcome is BackendOutcome.ALLOW:
        return AdjudicationAction.EXECUTE
    if outcome is BackendOutcome.BLOCK:
        return AdjudicationAction.BLOCK
    if outcome is BackendOutcome.REVIEW:
        return AdjudicationAction.REVIEW
    # UNAVAILABLE：按 on_unavailable
    if settings.on_unavailable is OnUnavailable.FAIL_OPEN:
        return AdjudicationAction.EXECUTE_UNREVIEWED
    if settings.on_unavailable is OnUnavailable.REQUIRE_HUMAN:
        return AdjudicationAction.REVIEW
    return AdjudicationAction.FAIL_CLOSED
