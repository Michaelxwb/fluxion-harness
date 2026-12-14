"""IM Gateway 验收环境种子：真实 control 数据（模型 / Agent / Bot / 用户 / 授权 / 身份）。

与 09 验收栈同一口径：真实 PostgreSQL、固定租户 `e2e-im-*`、可重复清理。
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from muad_console_platform.application.chat_token_service import hash_chat_token
from muad_console_platform.infrastructure.models.auth import (
    ROLE_ADMIN,  # noqa: F401
    ChatAccessToken,
)
from muad_console_platform.infrastructure.models.channel import BotAccount, ChannelIdentity
from muad_console_platform.infrastructure.models.control import (
    AgentAccessGrant,
    AgentDefinition,
    ModelCredential,
    ModelDefinition,
    ModelDeployment,
    PlatformUser,
)

TENANT = "e2e-im-gateway"
BOT_ID = "e2e-im-bot"
BOT_SECRET = "e2e-im-bot-secret"
MODEL_KEY = "e2e_im_model"
AGENT_KEY = "e2e_im_agent"
BOUND_EXTERNAL_USER_ID = "e2e-im-ext-bound"
UNBOUND_EXTERNAL_USER_ID = "e2e-im-ext-unbound"
CHAT_ID = "e2e-im-chat"
#: WEBCHAT 稳定入口（SYNC 受理走 HTTP→Runtime，不进网关队列）。
WEBCHAT_BOT_ID = "e2e-im-webchat"
#: 真实 CHAT Token（明文只用于测试内交换；库里只存摘要）。
CHAT_TOKEN = "e2e-im-chat-token"

# 需先删（有 FK 指向 bot_account / platform_user），再走 09 的 CONTROL_CLEANUP
IM_CONTROL_CLEANUP = (
    "DELETE FROM control.chat_session WHERE tenant_id = :t",
    "DELETE FROM control.chat_access_token WHERE tenant_id = :t",
    "DELETE FROM control.channel_identity WHERE tenant_id = :t",
    "DELETE FROM control.bind_code WHERE tenant_id = :t",
    # 入站审计（TASK-012）：租户级清理要带上，否则跑过的验收行会留下来干扰后续断言
    "DELETE FROM control.im_inbound_audit WHERE tenant_id = :t",
)


def _run_in_thread(factory: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """独立线程 + 独立事件循环执行：允许从 async fixture/测试内部安全调用。"""
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["value"] = asyncio.run(factory())
        except BaseException as exc:  # noqa: BLE001 - 原样抛回
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


async def _seed(session_factory: Any, llm_url: str) -> dict[str, Any]:
    async with session_factory() as session:
        model = ModelDefinition(
            tenant_id=TENANT,
            key=MODEL_KEY,
            name="IM E2E Model",
            model_id="gpt-4o-mini",
            provider_key="openai",
            # 模型池启用后输出预算必须显式：预占 = 输入估算 + 实际发送的 max_tokens
            # （`executor.reserved_tokens_for`），缺省即 MODEL_OUTPUT_BUDGET_INVALID。
            params_json={"temperature": 0.0, "max_tokens": 1024},
        )
        session.add(model)
        await session.flush()
        # 执行入口是成员凭据（逻辑模型不再持有连接/密钥）
        credential = ModelCredential(
            tenant_id=TENANT,
            key=f"{MODEL_KEY}-cred",
            provider_key="openai",
            base_url=f"{llm_url}/v1",
            api_key="e2e-model-key",
            api_key_digest=hashlib.sha256(b"e2e-model-key").hexdigest(),
            max_inflight=8,
        )
        session.add(credential)
        await session.flush()
        session.add(
            ModelDeployment(
                tenant_id=TENANT,
                key=f"{MODEL_KEY}-member",
                model_id=model.id,
                credential_id=credential.id,
                weight=1,
            )
        )
        await session.flush()
        agent = AgentDefinition(
            tenant_id=TENANT,
            key=AGENT_KEY,
            name="IM E2E Agent",
            instructions="You are the IM e2e agent.",
            model_id=model.id,
        )
        session.add(agent)
        await session.flush()
        user = PlatformUser(
            tenant_id=TENANT,
            user_code="e2e-im-user",
            display_name="IM E2E User",
            status="ACTIVE",
        )
        session.add(user)
        await session.flush()
        session.add(AgentAccessGrant(user_id=user.id, agent_id=agent.id, granted_by=user.id))
        bot = BotAccount(
            tenant_id=TENANT,
            channel="WECOM",
            name="IM E2E Bot",
            bot_id=BOT_ID,
            secret=BOT_SECRET,
            agent_id=agent.id,
            enabled=True,
        )
        session.add(bot)
        await session.flush()
        webchat_entry = BotAccount(
            tenant_id=TENANT,
            channel="WEBCHAT",
            name="IM E2E WebChat Entry",
            bot_id=WEBCHAT_BOT_ID,
            agent_id=agent.id,
            enabled=True,
            config_json={},
        )
        session.add(webchat_entry)
        await session.flush()
        now = datetime.now(UTC)
        session.add(
            ChatAccessToken(
                tenant_id=TENANT,
                platform_user_id=user.id,
                token_hash=hash_chat_token(CHAT_TOKEN),
                revision=1,
                issued_at=now,
                expires_at=now + timedelta(days=30),
            )
        )
        await session.flush()
        session.add(
            ChannelIdentity(
                tenant_id=TENANT,
                channel="WECOM",
                identity_key=f"WECOM:{BOT_ID}:{BOUND_EXTERNAL_USER_ID}",
                external_user_id=BOUND_EXTERNAL_USER_ID,
                bot_account_id=bot.id,
                platform_user_id=user.id,
            )
        )
        await session.commit()
        return {
            "tenant_id": TENANT,
            "agent_id": agent.id,
            "model_id": model.id,
            "platform_user_id": user.id,
            "bot_account_id": bot.id,
            "bot_id": BOT_ID,
            "bot_secret": BOT_SECRET,
            "bound_external_user_id": BOUND_EXTERNAL_USER_ID,
            "unbound_external_user_id": UNBOUND_EXTERNAL_USER_ID,
            "chat_id": CHAT_ID,
            "webchat_entry_id": webchat_entry.id,
            "chat_token": CHAT_TOKEN,
        }


def seed_control(llm_url: str) -> dict[str, Any]:
    """在 `e2e-im-gateway` 租户下写入一份可用控制数据；返回可被用例引用的 id。"""
    from muad_common import SharedSettings
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def run() -> dict[str, Any]:
        # 独立 engine（不碰被缓存的 engine）：验收栈存在多个事件循环
        engine = create_async_engine(SharedSettings().require_database_url())
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            return await _seed(session_factory, llm_url)
        finally:
            await engine.dispose()

    return _run_in_thread(run)


def seed_fingerprint() -> str:
    """种子数据指纹（对照清理结果用）。"""
    return hashlib.sha256(f"{TENANT}:{BOT_ID}".encode()).hexdigest()[:12]


__all__ = [
    "AGENT_KEY",
    "BOT_ID",
    "BOT_SECRET",
    "BOUND_EXTERNAL_USER_ID",
    "CHAT_ID",
    "CHAT_TOKEN",
    "IM_CONTROL_CLEANUP",
    "MODEL_KEY",
    "TENANT",
    "UNBOUND_EXTERNAL_USER_ID",
    "WEBCHAT_BOT_ID",
    "seed_control",
    "seed_fingerprint",
    "uuid",
]
