"""容量负载与报告共用同一种真实 WebChat 登录流程，限额和运行策略由各场景指定。"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from muad_console_platform.application.chat_token_service import (
    generate_chat_token,
    hash_chat_token,
)
from muad_console_platform.infrastructure.models.auth import ChatAccessToken
from muad_console_platform.infrastructure.models.channel import BotAccount
from muad_console_platform.infrastructure.models.control import (
    AgentAccessGrant,
    AgentDefinition,
    ModelCredential,
    ModelDefinition,
    ModelDeployment,
    PlatformUser,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.acceptance.capacity.stack import run_async
from tests.capacity.driver import ChatCredential


@dataclass(frozen=True, slots=True)
class SeededTenant:
    tenant_id: str
    agent_id: uuid.UUID
    model_id: uuid.UUID
    credential_id: uuid.UUID
    entry_id: uuid.UUID
    user_ids: tuple[uuid.UUID, ...]
    tokens: tuple[str, ...]


async def _seed_model(
    session: AsyncSession, tenant_id: str, prefix: str, name: str, probe_key: str, max_inflight: int
) -> tuple[uuid.UUID, uuid.UUID]:
    model = ModelDefinition(
        tenant_id=tenant_id,
        key=f"{prefix}-model-{uuid.uuid4().hex[:8]}",
        name=f"{name} Model",
        model_id="gpt-4o-mini",
        provider_key="openai",
        params_json={"temperature": 0.0, "max_tokens": 128},
    )
    session.add(model)
    await session.flush()
    credential = ModelCredential(
        tenant_id=tenant_id,
        key=f"{prefix}-cred-{uuid.uuid4().hex[:8]}",
        provider_key="openai",
        # 占位地址：栈起来后由 `bind_probe_credential` 回填真实探针地址。
        base_url="http://127.0.0.1:1/v1",
        api_key=probe_key,
        api_key_digest=hashlib.sha256(probe_key.encode()).hexdigest(),
        max_inflight=max_inflight,
    )
    session.add(credential)
    await session.flush()
    session.add(
        ModelDeployment(
            tenant_id=tenant_id,
            key=f"{prefix}-member-{uuid.uuid4().hex[:8]}",
            model_id=model.id,
            credential_id=credential.id,
            weight=1,
        )
    )
    return model.id, credential.id


async def _seed_users(
    session: AsyncSession, tenant_id: str, prefix: str, name: str, agent_id: uuid.UUID,
    tokens: tuple[str, ...],
) -> tuple[uuid.UUID, ...]:
    """每个虚拟用户独立授权，避免同用户并发上限改变负载形状。"""
    user_ids: list[uuid.UUID] = []
    for index, token in enumerate(tokens):
        user = PlatformUser(
            tenant_id=tenant_id,
            user_code=f"{prefix}-user-{index}-{uuid.uuid4().hex[:8]}",
            display_name=f"{name} User {index}",
        )
        session.add(user)
        await session.flush()
        session.add(
            AgentAccessGrant(user_id=user.id, agent_id=agent_id, granted_by=user.id)
        )
        session.add(
            ChatAccessToken(
                tenant_id=tenant_id,
                platform_user_id=user.id,
                token_hash=hash_chat_token(token),
                revision=1,
                issued_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(days=30),
            )
        )
        user_ids.append(user.id)
    return tuple(user_ids)


def seed_console(
    database_url: str, tenant_id: str, *, users: int, probe_key: str, max_inflight: int,
    prefix: str, name: str, entry_name: str, bot_prefix: str, runtime_config: dict[str, int | bool],
) -> SeededTenant:
    """在入口快照加载前，用同一事务创建模型、Agent、入口、用户与授权。"""
    tokens = tuple(generate_chat_token() for _ in range(users))

    async def seed() -> SeededTenant:
        engine = create_async_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                model_id, credential_id = await _seed_model(
                    session, tenant_id, prefix, name, probe_key, max_inflight
                )
                agent = AgentDefinition(
                    tenant_id=tenant_id,
                    key=f"{prefix}-agent-{uuid.uuid4().hex[:8]}",
                    name=f"{name} Agent",
                    instructions=f"You are a {name.lower()} agent.",
                    model_id=model_id,
                    runtime_config=runtime_config,
                )
                session.add(agent)
                await session.flush()
                entry = BotAccount(
                    tenant_id=tenant_id,
                    channel="WEBCHAT",
                    name=entry_name,
                    bot_id=f"{bot_prefix}-{uuid.uuid4().hex[:8]}",
                    agent_id=agent.id,
                    enabled=True,
                    config_json={},
                )
                session.add(entry)
                await session.flush()
                user_ids = await _seed_users(session, tenant_id, prefix, name, agent.id, tokens)
                return SeededTenant(
                    tenant_id=tenant_id, agent_id=agent.id, model_id=model_id,
                    credential_id=credential_id, entry_id=entry.id, user_ids=user_ids, tokens=tokens,
                )
        finally:
            await engine.dispose()

    result = run_async(seed)
    assert isinstance(result, SeededTenant)
    return result


def exchange_sessions(proxy_url: str, seeded: SeededTenant) -> tuple[ChatCredential, ...]:
    """经真实入口交换每位用户的 CHAT Cookie 与会话身份。"""
    credentials: list[ChatCredential] = []
    with httpx.Client(base_url=proxy_url, timeout=15.0, trust_env=False) as client:
        for index, token in enumerate(seeded.tokens):
            response = client.post("/api/v1/webchat/auth/exchange", json={"token": token})
            assert response.status_code == 200, f"第 {index} 份 Token 交换失败，HTTP {response.status_code}"
            data = response.json()["data"]
            assert data["user_id"] == str(seeded.user_ids[index]), "交换必须导出来源 Token 的用户"
            assert data["auth_context_id"] == data["session_id"], "上下文身份就是 CHAT 会话身份"
            cookie = response.cookies.get("muad_chat_session")
            assert cookie, "交换必须写独立 CHAT Cookie（原文只在 HttpOnly Cookie 里）"
            credentials.append(
                ChatCredential(cookie=cookie, context=data["session_id"], user_id=data["user_id"])
            )
    assert len(credentials) == len(seeded.user_ids)
    return tuple(credentials)
