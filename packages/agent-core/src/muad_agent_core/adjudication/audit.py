"""审核审计的纯契约（design §3.3.4 / §4.4）：构造 tool_call_audit 三列 + diagnostic + egress。

这里只负责"该写什么、值怎么算、如何断言"，不含 I/O：
- `command_hash()`：`sha256(下发文本)`，前缀 `sha256:`，与数据库 `final_command_hash` 同义（D5）；
- `verify_command_hash()`：审跑一致断言——`final_command_hash != sha256(下发文本)` 时抛
  `AuditConsistencyError`（fail-closed），由调用方转成拒绝+告警；
- `build_audit()`：组装 `adjudication_decision/adjudicator_ref/final_command_hash` +
  `diagnostic_json.adjudication` + `human_review`，**不承接**审核工具附加信息（score/findings/trace）；
- `build_egress()`：审核 MCP 调用的 egress_audit 行（target_type=MCP、business_trace_id=command_id）。

审计写失败由调用方吞掉并打告警/指标，**不阻断裁决**（本模块不抛除一致性断言外的异常）。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

#: 审计中禁止出现的审核工具附加信息字段（防误承接）。
_FORBIDDEN_EXTRAS = ("score", "findings", "trace", "evidence", "hits", "rules")

#: 审核官自由文本（reason/deny_reason）进诊断前裁剪，避免注入控制字符或撑爆日志。
_MAX_REASON_CHARS = 512

#: 事件轮廓展示的送审原文上限（仅存储截断后的文本；完整原文只存在内存与 hash）。
_MAX_COMMAND_CHARS = 1024

_SECRET_FLAGS = r"ticket|password|passwd|token|secret|api[-_]?key|auth|authorization|admin-token|key"
_CONNECTION_FLAGS = r"(?:admin-)?user(?:name)?|host|remote-path|path|file"
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+=/-]+")
_TICKET_RE = re.compile(r"mssb_[A-Za-z0-9_-]{4,}")
_URI_CREDENTIALS = re.compile(r"://[^/\s:@]+:[^/\s@]+@")


def _flag_value_pattern(names: str) -> re.Pattern[str]:
    """保留参数名和分隔符，完整匹配一个 shell 参数，包括拼接引号和截断的末尾。"""
    # --flag value 跳过参数名，--flag=value 则整体匹配（shlex.join 可能把等号两侧一起引用）。
    flag = rf"--?(?:{names})"
    return re.compile(
        rf"""(?=["']?({flag}(?:=|\s++)))(?:{flag}\s++)?"""
        r"""(?:[^\s"'\\]++|\\.?|'[^']*+'?|"(?:[^"\\]++|\\.?)*+"?)++""",
        re.IGNORECASE | re.DOTALL,
    )


_SECRET_FLAG_RE = _flag_value_pattern(_SECRET_FLAGS)
_PREVIEW_FLAG_RE = _flag_value_pattern(f"{_SECRET_FLAGS}|{_CONNECTION_FLAGS}")


def mask_command_text(text: str, *, mask_connections: bool = True) -> str:
    """审计入库时遮蔽凭据，公开展示时额外遮蔽连接参数。"""
    # URI 密码本身可能含 -token=，先保留 @ 边界完成脱敏。
    if "://" in text:
        text = _URI_CREDENTIALS.sub("://****:****@", text)
    mask = "****" if mask_connections else "***"
    text = _BEARER_RE.sub(r"\1" + mask, text)
    if "-" in text:
        flags = _PREVIEW_FLAG_RE if mask_connections else _SECRET_FLAG_RE
        text = flags.sub(r"\1" + mask, text)
    return _TICKET_RE.sub("mssb_****", text)


def _sanitize_audit_text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    cleaned = "".join(ch if ch.isprintable() or ch == "\t" else " " for ch in value)
    return mask_command_text(cleaned, mask_connections=False)[:limit]


class AuditConsistencyError(RuntimeError):
    """审跑一致断言失败：记录的 `final_command_hash` 与下发文本 hash 不一致。"""


def command_hash(command_text: str) -> str:
    return "sha256:" + sha256(command_text.encode("utf-8")).hexdigest()


def verify_command_hash(expected_hash: str, executed_text: str) -> None:
    """审跑一致断言：不等即 fail-closed（抛 `AuditConsistencyError`）。"""
    actual = command_hash(executed_text)
    if expected_hash != actual:
        raise AuditConsistencyError(
            f"final_command_hash mismatch: recorded={expected_hash} actual={actual}"
        )


@dataclass(frozen=True, slots=True)
class AdjudicationDiagnostic:
    """进 `diagnostic_json.adjudication` 的受控摘要（不含附加信息）。"""

    decision: str
    reason: str
    latency_ms: int
    mode: str
    on_unavailable: str
    adjudicator: str
    source: str = ""
    #: 命令所属域（skill/chat/task/egress），便于区分 mode 是哪个域的档位。
    domain: str = ""
    #: 域配置档位（settings.effective_mode(domain)），例如 skill=HIGH_RISK_ONLY。
    domain_mode: str = ""
    #: 全局档位（settings.mode），保留备查，不再作为展示口径。
    global_mode: str = ""
    #: 命中的启发式（block/review）；未命中或未生效为空串。落审计以统计命中率（D-5/FEAT-10）。
    heuristic: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": _sanitize_audit_text(self.reason, _MAX_REASON_CHARS),
            "latency_ms": self.latency_ms,
            "mode": self.mode,
            "on_unavailable": self.on_unavailable,
            "adjudicator": self.adjudicator,
            "source": self.source,
            "domain": self.domain,
            "domain_mode": self.domain_mode,
            "global_mode": self.global_mode,
            "heuristic": self.heuristic,
        }


@dataclass(frozen=True, slots=True)
class HumanReviewDiagnostic:
    outcome: str
    reviewer_id: str | None = None
    waited_ms: int | None = None
    deny_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reviewer_id": self.reviewer_id,
            "waited_ms": self.waited_ms,
            "deny_reason": _sanitize_audit_text(self.deny_reason, _MAX_REASON_CHARS),
        }


@dataclass(frozen=True, slots=True)
class AdjudicationAudit:
    """一次执行类调用的审核审计行（三列 + diagnostic）。"""

    adjudication_decision: str
    adjudicator_ref: str
    final_command_hash: str
    diagnostic_json: dict[str, Any] = field(default_factory=dict)

    def columns(self) -> dict[str, Any]:
        return {
            "adjudication_decision": self.adjudication_decision,
            "adjudicator_ref": self.adjudicator_ref,
            "final_command_hash": self.final_command_hash,
            "diagnostic_json": self.diagnostic_json,
        }


def build_audit(
    *,
    decision: str,
    adjudicator_ref: str,
    command_text: str,
    diagnostic: AdjudicationDiagnostic,
    human_review: HumanReviewDiagnostic | None = None,
) -> AdjudicationAudit:
    """组装审计行。`adjudicator_ref` 由后端自填（不含密钥）；不承接附加信息。"""
    adjudication_dict = diagnostic.as_dict()
    adjudication_dict["command_text"] = _sanitize_audit_text(command_text, _MAX_COMMAND_CHARS)
    diagnostic_dict: dict[str, Any] = {"adjudication": adjudication_dict}
    if human_review is not None:
        diagnostic_dict["human_review"] = human_review.as_dict()
    audit = AdjudicationAudit(
        adjudication_decision=decision,
        adjudicator_ref=adjudicator_ref,
        final_command_hash=command_hash(command_text),
        diagnostic_json=diagnostic_dict,
    )
    _assert_no_extras(audit)
    return audit


def _assert_no_extras(audit: AdjudicationAudit) -> None:
    """防御性：diagnostic 内若混入附加信息字段则拒绝（不应发生，契约即保证）。"""
    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _FORBIDDEN_EXTRAS:
                    raise ValueError(f"adjudication diagnostic must not carry {key!r}")
                _walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(audit.diagnostic_json)


def safe_write_audit(
    write: Callable[[], Any],
    *,
    on_error: Callable[[BaseException], None] | None = None,
) -> bool:
    """审计写失败**不阻断裁决**：吞异常、回调告警，返回是否成功（design §4.4）。"""
    try:
        write()
    except Exception as exc:  # noqa: BLE001 - 审计是旁路，失败只告警
        if on_error is not None:
            on_error(exc)
        return False
    return True


def build_egress(
    *,
    server_key: str,
    operation: str,
    command_id: str,
    latency_ms: int,
    status_code: int | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    """审核 MCP 调用的 egress_audit 行：target_type=MCP、business_trace_id=command_id。"""
    return {
        "target_type": "MCP",
        "target": server_key,
        "operation": operation,
        "business_trace_id": command_id,
        "latency_ms": latency_ms,
        "status_code": status_code,
        "error_code": error_code,
    }


def adjudication_columns(audit: Mapping[str, Any] | None) -> dict[str, Any]:
    """从 policy 透传的审核元数据里取 `tool_call_audit` 三列（无审核时返回空 dict）。

    纯函数、无 I/O：把"审核元数据 → 审计列 kwargs"的映射集中在一处，供
    runtime 审计写入器直接展开为 `record_tool_call(**adjudication_columns(m))`。
    """
    if not audit:
        return {}
    return {
        "adjudication_decision": audit.get("adjudication_decision"),
        "adjudicator_ref": audit.get("adjudicator_ref"),
        "final_command_hash": audit.get("final_command_hash"),
        "risk_level": audit.get("risk_level"),
    }


def merge_adjudication_diagnostic(
    diagnostic: Mapping[str, Any] | None, audit: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """把审核诊断（`diagnostic_json` 内的 `adjudication`/`human_review`）并入通用诊断。

    不覆盖通用诊断既有的键；无审核或无审核诊断时原样返回。
    """
    if not audit:
        return diagnostic
    adjudication_diagnostic = audit.get("diagnostic_json")
    if not adjudication_diagnostic:
        return diagnostic
    merged = dict(diagnostic or {})
    for key, value in adjudication_diagnostic.items():
        merged.setdefault(key, value)
    return merged
