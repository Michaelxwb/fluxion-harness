"""审核开关与降级矩阵（design §3.2.5 / §3.4.2）：纯函数，无 I/O，便于单测与快照冻结。

审核开关随 Run 快照冻结（只影响新 Run）。三个入口的缺省不同，别混用：
- `from_env()`：完全未配置任何**档位键**（`MODE` / `MODE_SKILL/CHAT/TASK/EGRESS`）时取全局
  `OBSERVE`（只记录不拦截）+ skill 域 `HIGH_RISK_ONLY`（只审高危）；一旦显式配置了档位键，未显式
  设置的域档位继承全局 `MODE`（只设 `BACKEND` / `SO_PATH` 等通路键不算决定审核范围）；
- `parse()`（快照/设置段）：缺省与非法值回落到最严 `ENFORCE` + `FAIL_CLOSED`，域档位缺省继承全局；
- dataclass 裸构造：`ENFORCE` + `FAIL_CLOSED`（供内部/测试基线）。
- 四个域档位 `mode_skill/mode_chat/mode_task/mode_egress`：显式值优先，未配继承全局；
  `HIGH_RISK_ONLY` 仅 skill 域合法；
- `on_unavailable`：FAIL_CLOSED（默认）/ REQUIRE_HUMAN / FAIL_OPEN。

`settle()` 把 (mode, on_unavailable, 后端结局) 收敛为 `AdjudicationAction`，由 policy 执行。
后端结局用 `BackendOutcome`：allow/block/review/unavailable（拿不到裁决即 unavailable）。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from muad_logging import get_logger

_LOGGER = get_logger(__name__)


class AdjudicationBackendKind(StrEnum):
    """审核后端装配形态：**互斥**，只装配一种。"""

    MCP = "mcp"  # 外部 MCP 服务器（生产默认）
    BUILTIN = "builtin"  # 进程内函数（验证/兜底）
    SO = "so"  # 原生 .so 库（ctypes，主流程可选）


class AdjudicationMode(StrEnum):
    ENFORCE = "ENFORCE"
    OBSERVE = "OBSERVE"
    OFF = "OFF"


class DomainMode(StrEnum):
    """域档位：在全局 mode 基础上增加仅 skill 域合法的 `HIGH_RISK_ONLY`。"""

    ENFORCE = "ENFORCE"
    OBSERVE = "OBSERVE"
    OFF = "OFF"
    HIGH_RISK_ONLY = "HIGH_RISK_ONLY"


ADJUDICATION_DOMAINS: tuple[str, ...] = ("skill", "chat", "task", "egress")
#: `policy["adjudication"]` 冻结段版本：v1 = 无域档位旧段（缺 schema_version 按 1 兼容），
#: v2 = 新段（显式域档位 + schema_version）。
ADJUDICATION_POLICY_SCHEMA_VERSION = 2


class AdjudicationConfigError(ValueError):
    """审核配置非法（如将 `HIGH_RISK_ONLY` 配到非 skill 域）。"""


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


_SCOPING_ENV_KEYS = (
    "MUAD_ADJUDICATION_MODE",
    "MUAD_ADJUDICATION_MODE_SKILL",
    "MUAD_ADJUDICATION_MODE_CHAT",
    "MUAD_ADJUDICATION_MODE_TASK",
    "MUAD_ADJUDICATION_MODE_EGRESS",
)


@dataclass(frozen=True, slots=True)
class AdjudicationSettings:
    mode: AdjudicationMode = AdjudicationMode.ENFORCE
    on_unavailable: OnUnavailable = OnUnavailable.FAIL_CLOSED
    #: 后端装配形态（互斥，只装配一种）。
    backend: AdjudicationBackendKind = AdjudicationBackendKind.MCP
    #: `backend=so` 时的 .so 绝对路径（空则视为未配置 → 该命令按 unavailable 收敛）。
    so_path: str = ""
    #: `backend=so` 时外层调用超时（秒）；需大于 .so 内部 LLM 超时 `CMDINSPECT_LLM_TIMEOUT`。
    so_timeout_seconds: float = 20.0
    #: 域档位（显式值优先、未配继承全局 mode；HIGH_RISK_ONLY 仅 skill 域合法）。
    mode_skill: DomainMode | None = None
    mode_chat: DomainMode | None = None
    mode_task: DomainMode | None = None
    mode_egress: DomainMode | None = None

    def _domain_mode(self, domain: str) -> DomainMode | None:
        return {
            "skill": self.mode_skill,
            "chat": self.mode_chat,
            "task": self.mode_task,
            "egress": self.mode_egress,
        }.get(domain)

    def effective_mode(self, domain: str | None = None) -> DomainMode:
        """全局 `MODE=OFF` 总闸压过一切域档位（RULE-D1）；否则域档位显式值优先，未配继承全局。"""
        if self.mode is AdjudicationMode.OFF:
            return DomainMode.OFF
        if domain is not None:
            explicit = self._domain_mode(domain)
            if explicit is not None:
                return explicit
        return DomainMode(self.mode.value)

    def frozen_payload(self) -> dict[str, Any]:
        """冻结进 `policy["adjudication"]` 的段（v2：域档位 + schema_version，无旧 `enabled`）。"""
        return {
            "schema_version": ADJUDICATION_POLICY_SCHEMA_VERSION,
            "adjudication_mode": self.mode.value,
            "mode_skill": self.mode_skill.value if self.mode_skill is not None else None,
            "mode_chat": self.mode_chat.value if self.mode_chat is not None else None,
            "mode_task": self.mode_task.value if self.mode_task is not None else None,
            "mode_egress": self.mode_egress.value if self.mode_egress is not None else None,
            "on_unavailable": self.on_unavailable.value,
            "adjudication_backend": self.backend.value,
            "adjudication_so_path": self.so_path,
            "adjudication_so_timeout_seconds": self.so_timeout_seconds,
        }

    def validate(self) -> None:
        """配置校验：`HIGH_RISK_ONLY` 仅允许出现在 skill 域。"""
        for domain in ADJUDICATION_DOMAINS:
            if domain != "skill" and self._domain_mode(domain) is DomainMode.HIGH_RISK_ONLY:
                raise AdjudicationConfigError(
                    f"HIGH_RISK_ONLY is only allowed for skill domain, got domain={domain}"
                )

    @classmethod
    def parse(cls, raw: object) -> AdjudicationSettings:
        """从快照/设置的松散字典解析，非法值回落到最严默认（ENFORCE + FAIL_CLOSED）。"""
        if not isinstance(raw, dict):
            return cls()
        mode = _coerce(AdjudicationMode, raw.get("adjudication_mode"), AdjudicationMode.ENFORCE)
        on_unavail = _coerce(
            OnUnavailable, raw.get("on_unavailable"), OnUnavailable.FAIL_CLOSED
        )
        backend = _coerce(
            AdjudicationBackendKind, raw.get("adjudication_backend"), AdjudicationBackendKind.MCP
        )
        so_path = raw.get("adjudication_so_path")
        return cls(
            mode=mode,
            on_unavailable=on_unavail,
            backend=backend,
            so_path=so_path if isinstance(so_path, str) else "",
            so_timeout_seconds=_coerce_positive_float(
                raw.get("adjudication_so_timeout_seconds"), 20.0
            ),
            mode_skill=_coerce_domain_mode(raw.get("mode_skill")),
            mode_chat=_coerce_domain_mode(raw.get("mode_chat")),
            mode_task=_coerce_domain_mode(raw.get("mode_task")),
            mode_egress=_coerce_domain_mode(raw.get("mode_egress")),
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AdjudicationSettings:
        """从环境变量解析（部署级默认；请求未携带冻结设置时使用）。

        键：`MUAD_ADJUDICATION_BACKEND`(mcp|builtin|so)、`MUAD_ADJUDICATION_SO_PATH`、
        `MUAD_ADJUDICATION_MODE`、`MUAD_ADJUDICATION_ON_UNAVAILABLE`，以及四个域档位
        `MUAD_ADJUDICATION_MODE_SKILL/CHAT/TASK/EGRESS`（显式值优先，否则继承全局 MODE）。
        兼容旧开关 `MUAD_ADJUDICATION_VERIFY_BUILTIN=1`（未显式指定 backend 时等价 builtin）。

        部署默认只在**未配置任何档位键（`MODE` / `MODE_SKILL/CHAT/TASK/EGRESS`）** 时生效：
        全局 `OBSERVE` + skill 域 `HIGH_RISK_ONLY`。一旦运维显式配置了任意一项
        （例如只设 `MUAD_ADJUDICATION_MODE=ENFORCE`），未配置的域档位必须继承全局，
        不能把 skill 域静默降成 `HIGH_RISK_ONLY`（那会让 normal skill 免审，属 fail-open）。
        """
        source = os.environ if env is None else env
        # 只有档位键才算"运维显式决定了审核范围"；BACKEND/SO_PATH 等是通路细节，
        # 单设它们不能把 skill 域的部署默认（HIGH_RISK_ONLY）关掉。
        configured = any(key in source for key in _SCOPING_ENV_KEYS)
        backend = _coerce(
            AdjudicationBackendKind,
            source.get("MUAD_ADJUDICATION_BACKEND"),
            AdjudicationBackendKind.MCP,
        )
        if "MUAD_ADJUDICATION_BACKEND" not in source and _truthy(
            source.get("MUAD_ADJUDICATION_VERIFY_BUILTIN")
        ):
            backend = AdjudicationBackendKind.BUILTIN
        # 全局 `MODE`：未配置→部署默认 OBSERVE；**配置了但非法**（大小写/拼写错误）不能静默
        # 回落到 OBSERVE（那等于把全局降成只观察、fail-open），改按最严 ENFORCE 并告警。
        raw_mode = source.get("MUAD_ADJUDICATION_MODE")
        mode = _coerce(AdjudicationMode, raw_mode, AdjudicationMode.OBSERVE)
        if raw_mode is not None and not _is_valid_enum(AdjudicationMode, raw_mode):
            _LOGGER.warning(
                "invalid MUAD_ADJUDICATION_MODE=%r; falling back to ENFORCE (fail-closed)",
                raw_mode,
            )
            mode = AdjudicationMode.ENFORCE
        on_unavail = _coerce(
            OnUnavailable, source.get("MUAD_ADJUDICATION_ON_UNAVAILABLE"), OnUnavailable.FAIL_CLOSED
        )
        return cls(
            mode=mode,
            on_unavailable=on_unavail,
            backend=backend,
            so_path=source.get("MUAD_ADJUDICATION_SO_PATH", "") or "",
            so_timeout_seconds=_coerce_positive_float(
                source.get("MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS"), 20.0
            ),
            mode_skill=(
                _coerce_domain_mode(source.get("MUAD_ADJUDICATION_MODE_SKILL"))
                if configured
                else DomainMode.HIGH_RISK_ONLY
            ),
            mode_chat=_coerce_domain_mode(source.get("MUAD_ADJUDICATION_MODE_CHAT")),
            mode_task=_coerce_domain_mode(source.get("MUAD_ADJUDICATION_MODE_TASK")),
            mode_egress=_coerce_domain_mode(source.get("MUAD_ADJUDICATION_MODE_EGRESS")),
        )


def _coerce_positive_float(value: object, default: float) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _truthy(value: object) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"} if value is not None else False


def _coerce[E: StrEnum](enum_type: type[E], value: object, default: E) -> E:
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError:
            return default
    return default


def _is_valid_enum(enum_type: type[StrEnum], value: object) -> bool:
    """`value` 是否是该枚举的合法成员（严格大小写，不做归一）。"""
    if not isinstance(value, str):
        return False
    try:
        enum_type(value)
    except ValueError:
        return False
    return True


def _coerce_domain_mode(value: object) -> DomainMode | None:
    """解析域档位：缺省/空串 → None（继承全局）；未知值 → ENFORCE（fail-safe）。"""
    if value is None:
        return None
    if isinstance(value, str):
        if value.strip() == "":
            return None
        try:
            return DomainMode(value)
        except ValueError:
            return DomainMode.ENFORCE
    return DomainMode.ENFORCE


def settle(
    mode: DomainMode,
    outcome: BackendOutcome,
    risk: str = "normal",
    *,
    on_unavailable: OnUnavailable = OnUnavailable.FAIL_CLOSED,
) -> AdjudicationAction:
    """降级矩阵：把 (effective_mode, on_unavailable, 后端结局) 收敛为单一动作。

    - `OFF`：不审直接执行（未审）。
    - `OBSERVE`：只记录不拦（含高危）；allow 放行，其余未审放行。
    - `ENFORCE` / `HIGH_RISK_ONLY`：按 ENFORCE 矩阵；`HIGH_RISK_ONLY` 的 risk 过滤在触发层。
    """
    del risk  # 预留：risk 由触发层与指标消费；动作矩阵本身不区分 high/normal。
    if mode is DomainMode.OFF:
        return AdjudicationAction.EXECUTE_UNREVIEWED
    if mode is DomainMode.OBSERVE:
        if outcome is BackendOutcome.ALLOW:
            return AdjudicationAction.EXECUTE
        return AdjudicationAction.EXECUTE_UNREVIEWED
    # ENFORCE / HIGH_RISK_ONLY
    if outcome is BackendOutcome.ALLOW:
        return AdjudicationAction.EXECUTE
    if outcome is BackendOutcome.BLOCK:
        return AdjudicationAction.BLOCK
    if outcome is BackendOutcome.REVIEW:
        return AdjudicationAction.REVIEW
    if on_unavailable is OnUnavailable.FAIL_OPEN:
        return AdjudicationAction.EXECUTE_UNREVIEWED
    if on_unavailable is OnUnavailable.REQUIRE_HUMAN:
        return AdjudicationAction.REVIEW
    return AdjudicationAction.FAIL_CLOSED
