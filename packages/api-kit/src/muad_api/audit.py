from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from typing import Any

from muad_common import SharedSettings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .context import current_trace_id

# 设计 §3.5 最低识别字段清单：Authorization / Cookie / Set-Cookie / api_key /
# access_token / refresh_token / secret / password（与 runtime 写入边界的口径一致），
# 加上 CHAT 两枚独立 Cookie 的**名字**（`muad_chat_session`/`muad_chat_csrf`，TASK-041）：
# `Cookie: muad_chat_session=…; muad_chat_csrf=…` 的 `cookie` 前缀键只吃掉第一对，
# 第二对必须按名字丢键，否则审计快照会留下会话原文（2026-10-18 TASK-045 canary 反查）。
SENSITIVE_KEY_MARKERS = (
    "password",
    "secret",
    "token",
    "api_key",
    "credential",
    "authorization",
    "cookie",
    "muad_chat_session",
    "muad_chat_csrf",
)

_AUDIT_INSERT = text(
    """
    INSERT INTO control.config_audit_log
        (id, tenant_id, actor_user_id, resource_type, resource_id, action,
         before_json, after_json, trace_id, source_ip)
    VALUES
        (:id, :tenant_id, :actor_user_id, :resource_type, :resource_id, :action,
         CAST(:before_json AS jsonb), CAST(:after_json AS jsonb), :trace_id, :source_ip)
    """
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in SENSITIVE_KEY_MARKERS)


def sanitize_audit_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): sanitize_audit_payload(item)
            for key, item in value.items()
            if not _is_sensitive_key(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_audit_payload(item) for item in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _as_json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(sanitize_audit_payload(value), ensure_ascii=False)


_AUDIT_INSERT_IGNORE_CONFLICT = text(
    _AUDIT_INSERT.text.rstrip() + " ON CONFLICT (id) DO NOTHING"
)


async def write_config_audit(
    session: AsyncSession,
    *,
    actor_user_id: uuid.UUID | str,
    resource_type: str,
    resource_id: uuid.UUID | str,
    action: str,
    before: Any = None,
    after: Any = None,
    tenant_id: str | None = None,
    source_ip: str | None = None,
    audit_id: uuid.UUID | None = None,
    ignore_conflict: bool = False,
) -> None:
    # 审计归属**不得**取自请求头派生的 `current_tenant_id()`：那是客户端可改写的值，
    # 否则审计里会出现「调用方自选租户」的行。缺省一律回落到部署默认租户，
    # 需要按租户归属的调用方必须**显式**传 `tenant_id`（用户态路由请传账号租户）。
    resolved_tenant = tenant_id or SharedSettings().default_tenant_id
    statement = _AUDIT_INSERT_IGNORE_CONFLICT if ignore_conflict else _AUDIT_INSERT
    await session.execute(
        statement,
        {
            "id": audit_id or uuid.uuid4(),
            "tenant_id": resolved_tenant,
            "actor_user_id": actor_user_id,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "action": action,
            "before_json": _as_json(before),
            "after_json": _as_json(after),
            "trace_id": current_trace_id() or None,
            "source_ip": source_ip,
        },
    )
