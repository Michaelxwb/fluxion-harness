"""TASK-039 验收环境：真实 PG/Redis/NFS + Console/Runtime/双 Worker/Gateway/渠道探针。

- 每个服务都是独立 uvicorn 子进程（真实进程、真实 HTTP），不覆盖任何业务路由；
- 依赖缺失一律 fail，不允许 skip 后冒充通过；
- 测试数据统一 `e2e-` 租户前缀，按 FK 依赖顺序清理。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from muad_contracts.platform_settings import PlatformSettings, parse_platform_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.acceptance.capacity.execution_support import prepare_model_control
from tests.acceptance.datastores import seed_platform_settings

TENANT = "e2e-task-schedule"
INTERNAL_TOKEN = "e2e-internal-service-token"
MODEL_API_KEY = "e2e-model-key"
SKILL_KEY = "e2e_policy_check"
SKILL_FRONTMATTER = {
    "invocation_contract": {
        "version": 1,
        "invocation": "stdin",
        "schema": {
            "type": "object",
            "properties": {
                "case": {"type": "string"},
                "customer": {"type": "string"},
                "index": {"type": "integer"},
                "gate": {"type": "string"},
            },
            "required": [],
            "additionalProperties": False,
        },
    }
}
BOT_ID = "e2e-bot"
BOT_SECRET = "e2e-bot-secret"
# Console 管理员账号（S-02）：让栈内能走**真实 Console API** 保存平台设置（真实登录会话 + CSRF）。
CONSOLE_ADMIN_USERNAME = "e2e-console-admin"
CONSOLE_ADMIN_PASSWORD = "e2e-console-admin-password"
READY_TIMEOUT_SEC = 45.0
# 时序节拍：本栈此前**全部沿用生产默认**（worker poll 5s / scheduler 10s / deadline sweep 30s /
# 投递 poll 5s / 投递退避 base 5），于是每条排队用例都要真等一个轮询周期、每条退避用例要真等
# 整段窗口。压小**不改变被测语义**：断言的是「最终发生」与「退避按几何级数增长
# （base × 2**attempts）」，不是节拍的绝对长度。镜像这些值的测试常量一律改读这里，避免
# 「默认一变、测试静默漂移」。
# **租约刻意不压**：`task_lease_sec` 须显著大于心跳间隔，否则一次调度延误就让租约按设计合法
# 过期，会被误判成「执行中失约」（同 dfx 栈 environment.py:61-66 的论证）。
WORKER_POLL_INTERVAL_SEC = 1
SCHEDULER_POLL_INTERVAL_SEC = 2
TASK_DEADLINE_SWEEP_INTERVAL_SEC = 2
DELIVERY_POLL_INTERVAL_SEC = 1

# 本栈按租户种下的平台设置（与生产同构）：原先靠子进程 env 注入的业务默认已迁到
# `control.platform_setting`（env 注入静默失效），改为 `start_live_stack` 启动时按本栈租户写一行
# revision=1。只列**需要非默认**的键，其余由 schema 默认补全（部分文档语义，见
# `tests.acceptance.datastores.seed_platform_settings`）。栈内断言从 `PLATFORM_SETTINGS` 取期望值，
# 不再镜像 env 常量（避免「默认一变、测试静默漂移」）。
PLATFORM_SETTINGS_OVERRIDES: dict[str, Any] = {
    # 投递退避 base：生产默认 5（→5/10/20/40）；压到 2 以省真实等待（几何规律不变）。
    # 批次并发上限：生产默认 8；压到 2 让「恰好 max_concurrency 个可行」成为可稳定观测的真实列状态。
    "task": {"delivery_backoff_base_sec": 2, "batch_max_concurrency": 2},
}
PLATFORM_SETTINGS: PlatformSettings = parse_platform_settings(PLATFORM_SETTINGS_OVERRIDES)

BATCH_SKILL_SCRIPT = (
    "import json, sys\n"
    "payload = json.loads(sys.stdin.read() or '{}')\n"
    "if 'customers' in payload:\n"
    "    print(json.dumps({'batch': {'items': [{'customer': c} for c in payload['customers']],"
    " 'max_concurrency': 2, 'aggregate_mode': 'ALL'}}))\n"
    "else:\n"
    "    print(json.dumps({'checked': payload.get('customer')}))\n"
)

SKILL_SCRIPT = (
    "import json, sys, pathlib\n"
    "payload = json.loads(sys.stdin.read() or '{}')\n"
    "side_effect = payload.get('side_effect_path')\n"
    "if side_effect:\n"
    "    with pathlib.Path(side_effect).open('a', encoding='utf-8') as stream:\n"
    "        stream.write('executed\\n')\n"
    "print(json.dumps({'checked': payload}, ensure_ascii=False))\n"
)

TASK_CLEANUP = (
    # v2 的投递、人工问题与检查点都物理引用 task_execution；先删子行再删执行行。
    "DELETE FROM task.task_delivery_attempt WHERE tenant_id = :t",
    "DELETE FROM task.task_delivery WHERE tenant_id = :t",
    "DELETE FROM task.message_outbox WHERE tenant_id = :t",
    "DELETE FROM task.task_human_interaction WHERE tenant_id = :t",
    "DELETE FROM task.task_execution_checkpoint WHERE tenant_id = :t",
    # 0019/0050：runtime_result_outbox 引用 (task_id, task_event_id)，runtime_operation
    # 引用 task_execution —— 必须先删引用方，否则 task_event/task_execution 的删除会撞 FK。
    "DELETE FROM task.runtime_result_outbox WHERE tenant_id = :t",
    "DELETE FROM task.runtime_operation WHERE tenant_id = :t",
    "DELETE FROM task.task_event WHERE tenant_id = :t",
    "DELETE FROM task.task_submission WHERE tenant_id = :t",
    # Schedule ↔ Revision、Fire ↔ Execution 是循环引用：先解环再按子行 → 父行删除。
    "UPDATE task.schedule_fire SET execution_id = NULL WHERE tenant_id = :t",
    "DELETE FROM task.task_execution WHERE tenant_id = :t",
    "DELETE FROM task.schedule_fire WHERE tenant_id = :t",
    "DELETE FROM task.task_schedule_draft WHERE tenant_id = :t",
    "UPDATE task.task_schedule SET current_revision_id = NULL WHERE tenant_id = :t",
    "DELETE FROM task.task_schedule_revision WHERE tenant_id = :t",
    "DELETE FROM task.task_schedule WHERE tenant_id = :t",
    "DELETE FROM task.delivery_route WHERE tenant_id = :t",
)

RUNTIME_CLEANUP = (
    # 0020 记忆重设计新增表先行：`memory_consolidation_job` 逻辑引用 snapshot/run，而
    # `user_memory_history.origin_id` 物理引用 `user_memory`。不清理它们时，租户级 purge 会
    # 留下**快照已删的 job**，下一个栈的 Runtime 后台泵 claim 到它即抛
    # `ValueError: source snapshot unavailable`（每秒一条 `memory_background_pump_failed`），
    # 整个记忆后台管线（含 consolidation 与过期清扫）停摆——表现为「本栈的 job 永远不被 claim」。
    "DELETE FROM runtime.memory_consolidation_job WHERE tenant_id = :t",
    "DELETE FROM runtime.memory_command_receipt WHERE tenant_id = :t",
    "DELETE FROM runtime.memory_scope WHERE tenant_id = :t",
    "DELETE FROM runtime.user_memory_history WHERE tenant_id = :t",
    "DELETE FROM runtime.user_memory WHERE tenant_id = :t",
    # 0019 新增的引用方先行：inbox→canonical_event/tool_operation、control_outbox→tool_operation、
    # tool_operation→run_record、run_continuation→run_record/runtime_snapshot。Runner 对每个 Run
    # 都会写 run_continuation 检查点，故所有租户清理都必须带这张表。
    "DELETE FROM runtime.tool_result_inbox WHERE tenant_id = :t",
    "DELETE FROM runtime.tool_control_outbox WHERE tenant_id = :t",
    "DELETE FROM runtime.tool_operation WHERE tenant_id = :t",
    "DELETE FROM runtime.run_continuation WHERE tenant_id = :t",
    "DELETE FROM runtime.canonical_event WHERE tenant_id = :t",
    "DELETE FROM runtime.run_interrupt WHERE tenant_id = :t",
    "DELETE FROM runtime.run_submission WHERE tenant_id = :t",
    # 0026/终态通知：通知行引用 run_record/conversation；入口指针引用 conversation。
    "DELETE FROM runtime.channel_notification WHERE tenant_id = :t",
    "DELETE FROM runtime.channel_notification_feed WHERE tenant_id = :t",
    "DELETE FROM runtime.channel_conversation WHERE tenant_id = :t",
    "DELETE FROM runtime.runtime_snapshot WHERE tenant_id = :t",
    "DELETE FROM runtime.run_record WHERE tenant_id = :t",
    "DELETE FROM runtime.conversation WHERE tenant_id = :t",
    "DELETE FROM runtime.egress_audit WHERE tenant_id = :t",
    "DELETE FROM runtime.tool_call_audit WHERE tenant_id = :t",
    "DELETE FROM runtime.model_invocation_audit WHERE tenant_id = :t",
    "DELETE FROM runtime.artifact WHERE tenant_id = :t",
)

CONTROL_CLEANUP = (
    # S-02 走真实 Console 登录/保存：会话（按账号归属，无 tenant_id 列）与账号连同登录/保存审计一并清零。
    "DELETE FROM control.console_session WHERE account_id IN "
    "(SELECT id FROM control.console_account WHERE tenant_id = :t)",
    "DELETE FROM control.console_account WHERE tenant_id = :t",
    "DELETE FROM control.config_audit_log WHERE tenant_id = :t",
    # 平台设置（本栈按租户种下的那行，见 PLATFORM_SETTINGS_OVERRIDES）：收尾清零，不污染后续运行。
    "DELETE FROM control.platform_setting WHERE tenant_id = :t",
    "DELETE FROM control.agent_skill_binding WHERE agent_id IN "
    "(SELECT id FROM control.agent_definition WHERE tenant_id = :t)",
    "DELETE FROM control.agent_mcp_binding WHERE agent_id IN "
    "(SELECT id FROM control.agent_definition WHERE tenant_id = :t)",
    # 绑定行引用 bot 与 platform_user：必须先删，否则 FK 拒绝清库。
    "DELETE FROM control.channel_identity WHERE tenant_id = :t",
    "DELETE FROM control.bot_account WHERE tenant_id = :t",
    "DELETE FROM control.skill_artifact WHERE skill_id IN "
    "(SELECT id FROM control.skill WHERE tenant_id = :t)",
    "DELETE FROM control.skill WHERE tenant_id = :t",
    "DELETE FROM control.agent_access_grant WHERE agent_id IN "
    "(SELECT id FROM control.agent_definition WHERE tenant_id = :t)",
    "DELETE FROM control.platform_user WHERE tenant_id = :t",
    "DELETE FROM control.agent_definition WHERE tenant_id = :t",
    # 成员 → 凭据 → 逻辑模型：执行入口先解绑，再删凭据与定义（复合外键顺序）
    "DELETE FROM control.model_deployment WHERE tenant_id = :t",
    "DELETE FROM control.model_credential WHERE tenant_id = :t",
    "DELETE FROM control.model_definition WHERE tenant_id = :t",
)


def require(name: str, value: str | None) -> str:
    if not value:
        pytest.fail(f"{name} 未配置：验收环境要求真实依赖，不得 skip")
    return value


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def distinct_free_ports(count: int) -> list[int]:
    """取 `count` 个互不相同的空闲端口：避免两个服务抢到同一个 ephemeral 端口。"""
    ports: list[int] = []
    while len(ports) < count:
        port = free_port()
        if port not in ports:
            ports.append(port)
    return ports


def build_skill_zip(root: Path, storage_key: str, *, body: str | None = None) -> str:
    """把真实 Skill 包写入共享 Artifact 根，返回真实 checksum。"""
    target = root / storage_key
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as staging:
        package = Path(staging)
        (package / "scripts").mkdir()
        (package / "scripts" / "main.py").write_text(body or SKILL_SCRIPT, encoding="utf-8")
        with zipfile.ZipFile(target, "w") as archive:
            archive.write(package / "scripts" / "main.py", "scripts/main.py")
    return "sha256:" + hashlib.sha256(target.read_bytes()).hexdigest()


@dataclass
class ServiceProcess:
    name: str
    module: str
    port: int
    env: dict[str, str]
    log_path: Path
    _process: subprocess.Popen[bytes] | None = field(default=None, init=False)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        log = self.log_path.open("wb")
        self._process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                f"{self.module}:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "error",
            ],
            env=self.env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready()

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError(
                    f"{self.name} exited early (code={self._process.returncode}): "
                    f"{self.log_path.read_text(errors='replace')[-2000:]}"
                )
            try:
                response = httpx.get(f"{self.url}/healthz", timeout=2.0)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError(f"{self.name} not ready in {READY_TIMEOUT_SEC}s: {self.log_path}")

    def stop(self) -> None:
        if self._process is None:
            return
        self._process.terminate()
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)


@dataclass
class LiveStack:
    console_url: str
    runtime_url: str
    worker_url: str
    worker2_url: str
    gateway_url: str
    channel_url: str
    llm_url: str
    artifact_root: Path
    tenant_id: str
    agent_id: uuid.UUID
    platform_user_id: uuid.UUID
    model_id: uuid.UUID
    skill_id: uuid.UUID
    skill_key: str
    bot_account_id: uuid.UUID
    bot_id: str
    batch_artifact_id: uuid.UUID = uuid.UUID(int=0)
    batch_storage_key: str = ""
    batch_checksum: str = ""
    processes: dict[str, ServiceProcess] = field(default_factory=dict)

    def service_headers(self) -> dict[str, str]:
        return {"X-Tenant-Id": self.tenant_id, "X-Internal-Service": INTERNAL_TOKEN}


def seed_v2_schedule(
    live_stack: LiveStack,
    *,
    cron: str | None = "0 9 * * *",
    recurrence_kind: str = "CRON",
    run_at: datetime | None = None,
    next_fire_at: datetime | None = None,
    name: str | None = None,
    input_template: dict[str, Any] | None = None,
    agent_prompt: str | None = None,
    with_submission_event: bool = False,
) -> str:
    """直插 v2 Schedule + Revision + DeliveryRoute（创建入口已是 Draft + 确认）。

    `test_schedules` / `test_environment` 只验证调度与清理事实，不重复覆盖 Draft 流程；
    Revision 的交付意图用 PUSH，让 Worker 能按真实路由投递。
    """
    schedule_id, revision_id, route_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    route_json = {
        "channel": "WECOM",
        "bot_id": getattr(live_stack, "bot_id", "e2e-no-bot"),
        "external_user_id": "e2e-external-user",
        "external_conversation_id": str(schedule_id) if agent_prompt is not None else "e2e-conversation",
    }
    payload = {
        "kind": "SKILL_PLAN",
        "skill_id": str(live_stack.skill_id),
        "input": input_template or {"case": "schedule"},
        "argv": [],
        "window": {"kind": "DAY", "offset": 0},
    }
    if agent_prompt is not None:
        payload = {"kind": "AGENT_TURN", "prompt": agent_prompt, "tools_allow": []}

    async def seed(factory: Any) -> None:
        async with factory() as session, session.begin():
            await session.execute(
                text(
                    "INSERT INTO task.delivery_route "
                    "(id, tenant_id, channel, bot_id, platform_user_id, external_user_id, "
                    " external_conversation_id, route_json, route_hash, status, is_deleted) "
                    "VALUES (:id, :tenant, 'WECOM', :bot_id, :user_id, 'e2e-external-user', "
                    " :conversation, CAST(:route_json AS jsonb), :route_hash, 'ACTIVE', false)"
                ),
                {
                    "id": route_id,
                    "tenant": live_stack.tenant_id,
                    "bot_id": getattr(live_stack, "bot_id", "e2e-no-bot"),
                    "user_id": live_stack.platform_user_id,
                    "conversation": route_json["external_conversation_id"],
                    "route_json": json.dumps(route_json),
                    "route_hash": "sha256:" + route_id.hex,
                },
            )
            await session.execute(
                text(
                    "INSERT INTO task.task_schedule "
                    "(id, tenant_id, owner_user_id, agent_id, name, status, config_version, "
                    " next_fire_at, created_by, is_deleted) "
                    "VALUES (:id, :tenant, :owner, :agent, :name, 'ACTIVE', 1, :next_fire, :owner, false)"
                ),
                {
                    "id": schedule_id,
                    "tenant": live_stack.tenant_id,
                    "owner": live_stack.platform_user_id,
                    "agent": live_stack.agent_id,
                    "name": name or f"e2e-schedule-{schedule_id.hex[:8]}",
                    "next_fire": next_fire_at or run_at or datetime.now(UTC),
                },
            )
            await session.execute(
                text(
                    "INSERT INTO task.task_schedule_revision "
                    "(id, tenant_id, schedule_id, revision_no, mode, instruction_raw, normalized_goal, "
                    " recurrence_kind, cron_expr, run_at, timezone, schedule_policy, context_json, "
                    " payload_kind, payload_json, session_target, tools_policy_json, delivery_intent, "
                    " delivery_route_id, preflight_json, created_by, "
                    " is_deleted) "
                    "VALUES (:id, :tenant, :schedule_id, 1, :mode, 'e2e schedule', 'e2e schedule', "
                    " :recurrence_kind, :cron, :run_at, 'Asia/Shanghai', '{}'::jsonb, '{}'::jsonb, "
                    " :kind, CAST(:payload AS jsonb), 'isolated', '{}'::jsonb, 'PUSH', "
                    " :route_id, '{}'::jsonb, :owner, false)"
                ),
                {
                    "id": revision_id,
                    "tenant": live_stack.tenant_id,
                    "schedule_id": schedule_id,
                    "mode": "AGENTIC" if agent_prompt is not None else "SKILL",
                    "kind": payload["kind"],
                    "recurrence_kind": recurrence_kind,
                    "cron": cron,
                    "run_at": run_at,
                    "payload": json.dumps(payload),
                    "route_id": route_id,
                    "owner": live_stack.platform_user_id,
                },
            )
            await session.execute(
                text("UPDATE task.task_schedule SET current_revision_id = :id WHERE id = :schedule_id"),
                {"id": revision_id, "schedule_id": schedule_id},
            )
            if with_submission_event:
                await session.execute(
                    text(
                        "INSERT INTO task.task_submission "
                        "(tenant_id, idempotency_key, endpoint, request_fingerprint, actor_user_id, "
                        " schedule_id, response_json) "
                        "VALUES (:tenant, :key, 'SCHEDULE', :fingerprint, :actor, :schedule_id, '{}'::jsonb)"
                    ),
                    {
                        "tenant": live_stack.tenant_id,
                        "key": f"e2e-cleanup-{schedule_id}",
                        "fingerprint": "sha256:" + schedule_id.hex,
                        "actor": live_stack.platform_user_id,
                        "schedule_id": schedule_id,
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO task.task_event "
                        "(tenant_id, entity_type, entity_id, seq, event_type, payload_json) "
                        "VALUES (:tenant, 'SCHEDULE', :schedule_id, 1, 'CREATED', '{}'::jsonb)"
                    ),
                    {"tenant": live_stack.tenant_id, "schedule_id": schedule_id},
                )

    run_db(seed)
    return str(schedule_id)


def _service_env(base: dict[str, str], **overrides: str) -> dict[str, str]:
    env = {**base, **overrides}
    env["DEFAULT_TENANT_ID"] = TENANT
    env["INTERNAL_SERVICE_TOKEN"] = INTERNAL_TOKEN
    return env


def seed_control(
    database_url: str,
    llm_url: str,
    artifact_root: Path,
) -> dict[str, Any]:
    from muad_console_platform.application.auth_service import hash_password
    from muad_console_platform.infrastructure.models.auth import ConsoleAccount
    from muad_console_platform.infrastructure.models.channel import BotAccount, ChannelIdentity
    from muad_console_platform.infrastructure.models.control import (
        AgentAccessGrant,
        AgentDefinition,
        AgentSkillBinding,
        ModelCredential,
        ModelDefinition,
        ModelDeployment,
        PlatformUser,
        Skill,
        SkillArtifact,
    )

    async def seed() -> dict[str, Any]:
        engine = create_async_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            model = ModelDefinition(
                tenant_id=TENANT,
                key=f"e2e-model-{uuid.uuid4().hex[:8]}",
                name="E2E Model",
                model_id="gpt-4o-mini",
                provider_key="openai",
                # 模型池启用后输出预算必须显式（预占按实际发送的 max_tokens 计算）。
                params_json={"temperature": 0.0, "max_tokens": 1024},
            )
            session.add(model)
            await session.flush()
            # 执行入口是成员凭据（逻辑模型不再持有连接/密钥）
            credential = ModelCredential(
                tenant_id=TENANT,
                key=f"e2e-cred-{uuid.uuid4().hex[:8]}",
                provider_key="openai",
                base_url=f"{llm_url}/v1",
                api_key=MODEL_API_KEY,
                api_key_digest=hashlib.sha256(MODEL_API_KEY.encode()).hexdigest(),
                max_inflight=8,
            )
            session.add(credential)
            await session.flush()
            session.add(
                ModelDeployment(
                    tenant_id=TENANT,
                    key=f"e2e-member-{uuid.uuid4().hex[:8]}",
                    model_id=model.id,
                    credential_id=credential.id,
                    weight=1,
                )
            )
            await session.flush()
            agent = AgentDefinition(
                tenant_id=TENANT,
                key=f"e2e-agent-{uuid.uuid4().hex[:8]}",
                name="E2E Agent",
                instructions="You are an e2e agent.",
                model_id=model.id,
                runtime_config={"max_model_retries": 1},
            )
            session.add(agent)
            await session.flush()
            user = PlatformUser(
                tenant_id=TENANT,
                user_code=f"e2e-user-{uuid.uuid4().hex[:8]}",
                display_name="E2E User",
            )
            session.add(user)
            await session.flush()
            session.add(AgentAccessGrant(user_id=user.id, agent_id=agent.id, granted_by=user.id))
            skill = Skill(
                tenant_id=TENANT,
                key=f"{SKILL_KEY}-{uuid.uuid4().hex[:8]}",
                name="E2E Policy Check",
                description="e2e async skill",
                user_scope="ALL",
                enabled=True,
            )
            session.add(skill)
            await session.flush()
            storage_key = f"skills/{skill.id}/v1/skill.zip"
            checksum = build_skill_zip(artifact_root, storage_key)
            artifact = SkillArtifact(
                skill_id=skill.id,
                version="1.0.0",
                checksum=checksum,
                storage_key=storage_key,
                execution_mode="ASYNC",
                instructions="",
                package_size=(artifact_root / storage_key).stat().st_size,
                validation_status="READY",
                frontmatter_json=SKILL_FRONTMATTER,
                created_by=user.id,
            )
            session.add(artifact)
            await session.flush()
            skill.current_artifact_id = artifact.id
            batch_storage_key = f"skills/{skill.id}/batch/skill.zip"
            batch_checksum = build_skill_zip(
                artifact_root, batch_storage_key, body=BATCH_SKILL_SCRIPT
            )
            batch_artifact = SkillArtifact(
                skill_id=skill.id,
                version="batch-1.0.0",
                checksum=batch_checksum,
                storage_key=batch_storage_key,
                execution_mode="ASYNC",
                instructions="",
                package_size=(artifact_root / batch_storage_key).stat().st_size,
                validation_status="READY",
                frontmatter_json=SKILL_FRONTMATTER,
                created_by=user.id,
            )
            session.add(batch_artifact)
            await session.flush()
            session.add(AgentSkillBinding(agent_id=agent.id, skill_id=skill.id, sort_order=0))
            bot = BotAccount(
                tenant_id=TENANT,
                channel="WECOM",
                name="E2E Bot",
                bot_id=BOT_ID,
                secret=BOT_SECRET,
                agent_id=agent.id,
                enabled=True,
            )
            session.add(bot)
            await session.flush()
            # 投递前复核按「原入口 + 接收者」重建授权：没有绑定行就是未授权（403）。
            # 验收的接收者是固定外部 id，绑定到本栈的平台用户（该用户已有 ACTIVE 状态与 Agent 授权）。
            session.add_all(
                [
                    ChannelIdentity(
                        tenant_id=TENANT,
                        channel="WECOM",
                        identity_key=f"WECOM:{BOT_ID}:{external_user_id}",
                        external_user_id=external_user_id,
                        bot_account_id=bot.id,
                        platform_user_id=user.id,
                    )
                    for external_user_id in (
                        "e2e-external-user",
                        "submission-recipient",
                        "e07-canary-user",
                        "s07-external-user",
                        "dfx-delivery-user",
                        "dfx-recovery-user",
                        "user-1",
                    )
                ]
            )
            await session.flush()
            # 真实 Console 管理员（S-02 用真实登录会话 + CSRF 走 Console API 保存设置）。
            session.add(
                ConsoleAccount(
                    tenant_id=TENANT,
                    username=CONSOLE_ADMIN_USERNAME,
                    display_name="E2E Console Admin",
                    password_hash=hash_password(CONSOLE_ADMIN_PASSWORD),
                    role="ADMIN",
                    enabled=True,
                )
            )
            await session.commit()
            ids: dict[str, Any] = {
                "agent_id": agent.id,
                "user_id": user.id,
                "model_id": model.id,
                "skill_id": skill.id,
                "skill_key": skill.key,
                "batch_artifact_id": batch_artifact.id,
                "batch_storage_key": batch_storage_key,
                "batch_checksum": batch_checksum,
                "bot_account_id": bot.id,
            }
        await engine.dispose()
        return ids

    return cast(dict[str, Any], _run_async(seed))


def cleanup(database_url: str, artifact_root: Path) -> None:
    async def purge() -> None:
        engine = create_async_engine(database_url)
        async with engine.begin() as connection:
            for statement in (*TASK_CLEANUP, *RUNTIME_CLEANUP, *CONTROL_CLEANUP):
                await connection.execute(text(statement), {"t": TENANT})
        await engine.dispose()

    _run_async(purge)
    if artifact_root.exists():
        for path in sorted(artifact_root.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink(missing_ok=True)
            elif path.is_dir():
                path.rmdir()


def _run_async(factory: Any) -> Any:
    import asyncio

    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["value"] = asyncio.run(factory())
        except BaseException as exc:  # noqa: BLE001 - 原样抛回
            outcome["error"] = exc

    import threading

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def run_db(coro_factory: Any) -> Any:
    """在独立事件循环访问真实 PostgreSQL。"""
    from muad_common import SharedSettings

    async def runner() -> Any:
        engine = create_async_engine(SharedSettings().require_database_url())
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            return await coro_factory(factory)
        finally:
            await engine.dispose()

    return _run_async(runner)


def _wait_readyz(url: str, *, timeout_sec: float = READY_TIMEOUT_SEC) -> None:
    """等真实服务 `/readyz` 到 200（依赖就绪，而非仅进程存活）；有界，超时给最后盘面。"""
    deadline = time.monotonic() + timeout_sec
    status = 0
    while time.monotonic() < deadline:
        try:
            status = httpx.get(f"{url}/readyz", timeout=2.0).status_code
        except httpx.HTTPError:
            status = 0
        if status == 200:
            return
        time.sleep(0.2)
    raise AssertionError(f"{url}/readyz 未在 {timeout_sec}s 内就绪：{status}")


def start_live_stack(root: Path) -> tuple[LiveStack, list[ServiceProcess]]:
    from muad_common import SharedSettings

    settings = SharedSettings()
    database_url = require("DATABASE_URL", settings.database_url)
    redis_url = require("REDIS_URL", settings.redis_url)

    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    artifact_root = root / "artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)
    skill_cache_root = root / "skill-cache"
    skill_cache_root.mkdir(parents=True, exist_ok=True)

    base_env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "REDIS_URL": redis_url,
        "ARTIFACT_ROOT": str(artifact_root),
        "SKILL_CACHE_ROOT": str(skill_cache_root),
        # 验收栈在宿主直接执行受控测试 Skill；生产仍必须 bwrap。
        "SANDBOX_MODE": "dev-unsafe",
        "WORKER_POLL_INTERVAL_SEC": str(WORKER_POLL_INTERVAL_SEC),
        "SCHEDULER_POLL_INTERVAL_SEC": str(SCHEDULER_POLL_INTERVAL_SEC),
        "TASK_DEADLINE_SWEEP_INTERVAL_SEC": str(TASK_DEADLINE_SWEEP_INTERVAL_SEC),
        "DELIVERY_POLL_INTERVAL_SEC": str(DELIVERY_POLL_INTERVAL_SEC),
    }

    (
        console_port, runtime_port, worker_port, worker2_port,
        gateway_port, channel_port, connector_port, llm_port,
    ) = distinct_free_ports(8)

    console_url = f"http://127.0.0.1:{console_port}"
    runtime_url = f"http://127.0.0.1:{runtime_port}"
    worker_url = f"http://127.0.0.1:{worker_port}"
    worker2_url = f"http://127.0.0.1:{worker2_port}"
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    channel_url = f"http://127.0.0.1:{channel_port}"
    connector_url = f"http://127.0.0.1:{connector_port}"
    llm_url = f"http://127.0.0.1:{llm_port}"

    processes: list[ServiceProcess] = []

    def spawn(name: str, module: str, port: int, **env: str) -> ServiceProcess:
        process = ServiceProcess(
            name=name,
            module=module,
            port=port,
            env=_service_env(base_env, **env),
            log_path=logs / f"{name}.log",
        )
        processes.append(process)
        return process

    llm_probe = spawn("llm-probe", "tests.e2e.openai_probe_app", llm_port)
    channel_probe = spawn("channel-probe", "tests.acceptance.task_schedule.channel_probe", channel_port)
    console = spawn(
        "console",
        "muad_console_platform.main",
        console_port,
        AGENT_WORKER_URL=worker_url,
    )
    runtime = spawn(
        "runtime",
        "muad_agent_runtime.main",
        runtime_port,
        CONSOLE_PLATFORM_URL=console_url,
        AGENT_WORKER_URL=worker_url,
        # Run 终态由 Runtime 的投递泵按持久意图（channel_notification PENDING）发到 Gateway：
        # 缺这个 env 泵会打到默认地址，终态文本永远到不了网关。
        IM_GATEWAY_URL=gateway_url,
    )
    worker = spawn(
        "worker-1",
        "muad_agent_worker.main",
        worker_port,
        CONSOLE_PLATFORM_URL=console_url,
        IM_GATEWAY_URL=gateway_url,
        # 0019 起根 Task 终态结果必须回流 Runtime 内部端点（TASK-002 的 result dispatcher）；
        # 缺这个 env 会退到默认端口、投递全部 RESULT_HTTP_RETRY。
        AGENT_RUNTIME_URL=runtime_url,
    )
    worker2 = spawn(
        "worker-2",
        "muad_agent_worker.main",
        worker2_port,
        CONSOLE_PLATFORM_URL=console_url,
        IM_GATEWAY_URL=gateway_url,
        AGENT_RUNTIME_URL=runtime_url,
    )
    gateway = spawn(
        "gateway",
        "muad_im_gateway.main",
        gateway_port,
        CONSOLE_PLATFORM_URL=console_url,
        AGENT_RUNTIME_URL=runtime_url,
        # TASK-009 起 WECOM 的发送在独立 Connector：Gateway 只把命令写 im.outbound。
        GATEWAY_ROUTED_CHANNELS="WECOM",
        CHANNEL_PROBE_URL=f"{channel_url}/probe/deliveries",
    )
    connector = spawn(
        "connector",
        "muad_im_connector.main",
        connector_port,
        CONSOLE_PLATFORM_URL=console_url,
        CHANNEL_PROBE_URL=f"{channel_url}/probe/deliveries",
        CONNECTOR_HANDLED_CHANNELS="WECOM",
        CONNECTOR_OWNER_ID=f"task-schedule-{uuid.uuid4().hex[:8]}",
    )

    llm_probe.start()
    channel_probe.start()
    cleanup(database_url, artifact_root)
    ids = seed_control(database_url, llm_url, artifact_root)
    # 隔离栈首次模型请求可能早于 Runtime 首轮恢复，随种子一起初始化真实 Redis 控制面。
    if os.environ.get("MUAD_ACCEPTANCE_SHARED_DB") != "1":
        prepare_model_control(TENANT, redis_url=redis_url)
    # 与生产同构：把原先 env 注入的业务默认按本栈租户种一行平台设置（服务在此之后才起）。
    seed_platform_settings(database_url, TENANT, PLATFORM_SETTINGS_OVERRIDES)
    console.start()
    runtime.start()
    worker.start()
    worker2.start()
    gateway.start()
    connector.start()
    # Connector 的 /readyz 在快照应用后才 200：此时 bot snapshot 已应用、lease 已取得，
    # task 结果投递不会落在“命令有生产者、暂时没有消费者”的窗口里。
    _wait_readyz(connector_url)

    stack = LiveStack(
        processes={process.name: process for process in processes},
        console_url=console_url,
        runtime_url=runtime_url,
        worker_url=worker_url,
        worker2_url=worker2_url,
        gateway_url=gateway_url,
        channel_url=channel_url,
        llm_url=llm_url,
        artifact_root=artifact_root,
        tenant_id=TENANT,
        agent_id=ids["agent_id"],
        platform_user_id=ids["user_id"],
        model_id=ids["model_id"],
        skill_id=ids["skill_id"],
        skill_key=ids["skill_key"],
        bot_account_id=ids["bot_account_id"],
        bot_id=BOT_ID,
        batch_artifact_id=ids["batch_artifact_id"],
        batch_storage_key=ids["batch_storage_key"],
        batch_checksum=ids["batch_checksum"],
    )
    return stack, processes


def stop_live_stack(processes: list[ServiceProcess]) -> None:
    for process in reversed(processes):
        process.stop()


def clear_engine_caches() -> None:
    """服务子进程已退出：清理本进程可能缓存过的 engine/session factory。"""
    from muad_agent_runtime.infrastructure import db as runtime_db
    from muad_agent_worker.infrastructure import db as worker_db
    from muad_console_platform.infrastructure import db as console_db

    for module in (runtime_db, worker_db, console_db):
        module.get_engine.cache_clear()
        module.get_session_factory.cache_clear()


run_async = _run_async

__all__ = [
    "BOT_ID",
    "INTERNAL_TOKEN",
    "LiveStack",
    "PLATFORM_SETTINGS",
    "PLATFORM_SETTINGS_OVERRIDES",
    "SKILL_KEY",
    "TENANT",
    "cleanup",
    "clear_engine_caches",
    "distinct_free_ports",
    "free_port",
    "require",
    "run_async",
    "run_db",
    "seed_control",
    "start_live_stack",
    "stop_live_stack",
]
