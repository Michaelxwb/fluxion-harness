"""IM Gateway 基础验收环境：真实进程 + 真实依赖（PG / Redis / 模型探针 / WS 探针 / 渠道探针）。

与 09 验收栈同一口径：每个服务是独立 uvicorn 子进程（真实进程、真实 HTTP），
数据库与 Redis 用真实实例，缺依赖即失败（不 skip）。数据统一使用 `e2e-im-*` 租户，
fixture finally 清理；两个 Runtime 实例与真实 Worker 进程由 TASK-030 提供。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import redis
from muad_common import SharedSettings
from muad_contracts.platform_settings import PlatformSettings, parse_platform_settings
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.acceptance.capacity.execution_support import prepare_model_control
from tests.acceptance.datastores import seed_platform_settings
from tests.acceptance.task_schedule.environment import (  # 复用 09 真实验收栈原语
    CONTROL_CLEANUP,
    READY_TIMEOUT_SEC,
    RUNTIME_CLEANUP,
    TASK_CLEANUP,
    ServiceProcess,
    clear_engine_caches,
    distinct_free_ports,
    free_port,
    require,
    run_db,
)
from tests.e2e.seed_im_gateway import (
    BOT_ID,
    BOT_SECRET,
    BOUND_EXTERNAL_USER_ID,
    CHAT_ID,
    IM_CONTROL_CLEANUP,
    TENANT,
    UNBOUND_EXTERNAL_USER_ID,
    seed_control,
)

INTERNAL_TOKEN = "e2e-im-internal-service-token"

# 本栈按租户种下的平台设置（与生产同构）：原先靠子进程 env 注入的业务默认已迁到
# `control.platform_setting`（env 注入静默失效），改为 `start_gateway_stack` 启动时按本栈租户写一行
# revision=1。只列**需要非默认**的键，其余由 schema 默认补全（部分文档语义，见
# `tests.acceptance.datastores.seed_platform_settings`）。
PLATFORM_SETTINGS_OVERRIDES: dict[str, Any] = {
    # 展示节拍：生产默认 5s（客户端每帧整帧重排 + 滚动到底）；验收里压到 1s（schema 下界）——
    # 一次几秒的运行在 5s 节拍下压根不会产生 tick 帧，那条路径（`iter_with_ticks` + tick 分支 +
    # 令牌预算）在 E2E 里就没人走。生产默认值由毫秒级单测钉住。
    "im": {"progress_interval_sec": 1},
    # 投递退避 base：生产默认 5；压到 1（下界）省真实等待 —— 本栈没有任何用例断言窗口值
    # （`test_b127` 只断言「耗尽后 FAILED 且任务不被吞掉」），仍在投递轮询粒度（1s）的 16 倍。
    "task": {"delivery_backoff_base_sec": 1},
    # 记忆提炼租约（生产默认 60；校验要求 ≥ consolidation_timeout_sec + 15 = 45）：E-06 要观测
    # "claim 执行者被 SIGKILL 后另一实例在租约过期时接管"，60s 只是墙钟等待，不改变接管语义；
    # 生产默认值由平台设置单测钉住，本栈只压等待窗口。
    "memory": {"consolidation_lease_sec": 45},
}
PLATFORM_SETTINGS: PlatformSettings = parse_platform_settings(PLATFORM_SETTINGS_OVERRIDES)

__all__ = [
    "BOT_ID",
    "BOT_SECRET",
    "BOUND_EXTERNAL_USER_ID",
    "CHAT_ID",
    "INTERNAL_TOKEN",
    "PLATFORM_SETTINGS",
    "PLATFORM_SETTINGS_OVERRIDES",
    "READY_TIMEOUT_SEC",
    "TENANT",
    "UNBOUND_EXTERNAL_USER_ID",
    "GatewayStack",
    "ServiceProcess",
    "clear_engine_caches",
    "cleanup",
    "count_tenant_rows",
    "free_port",
    "latest_run_id",
    "purge_tenant",
    "require",
    "reset_redis_state",
    "restart_process",
    "run_db",
    "start_gateway_stack",
    "wait_for_memory_background_idle",
    "wait_for_new_run_terminal",
    "stop_gateway_stack",
]


@dataclass
class GatewayStack:
    console_url: str
    runtime_url: str
    runtime2_url: str
    worker_url: str
    gateway_url: str
    connector_url: str
    llm_url: str
    wecom_ws_url: str
    artifact_root: Path
    tenant_id: str
    agent_id: uuid.UUID
    platform_user_id: uuid.UUID
    model_id: uuid.UUID
    bot_account_id: uuid.UUID
    bot_id: str
    bot_secret: str
    bound_external_user_id: str
    unbound_external_user_id: str
    chat_id: str
    #: WEBCHAT 稳定入口与真实 CHAT Token（S-08 的 SYNC 受理走真实 CHAT 交换 + 网关提交）。
    webchat_entry_id: uuid.UUID
    chat_token: str
    processes: dict[str, ServiceProcess] = field(default_factory=dict)
    ws_probe: object | None = None

    def service_headers(self) -> dict[str, str]:
        return {"X-Tenant-Id": self.tenant_id, "X-Internal-Service": INTERNAL_TOKEN}


def _service_env(base: dict[str, str], **overrides: str) -> dict[str, str]:
    env = {**base, **overrides}
    env["DEFAULT_TENANT_ID"] = TENANT
    env["INTERNAL_SERVICE_TOKEN"] = INTERNAL_TOKEN
    return env


def start_gateway_stack(
    root: Path,
    *,
    ws_probe_url: str | None = None,
    ws_ca_file: str | None = None,
    gateway_env: dict[str, str] | None = None,
) -> tuple[GatewayStack, list[ServiceProcess]]:
    """启动本栈的全部进程。

    `ws_probe_url`/`ws_ca_file` 指向真实本地企微 WS 探针：长连接由**独立 Connector 进程**
    持有（TASK-009 起与生产同构），Gateway 只做请求面路由 —— 入站经 `im.inbound` 消费、
    出站经 `im.outbound` 回 Connector。`gateway_env` 是栈级渠道配置的注入点（例如 webhook
    通道的签名密钥）。
    """
    settings = SharedSettings()
    database_url = require("DATABASE_URL", settings.database_url)
    redis_url = require("REDIS_URL", settings.redis_url)

    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    artifact_root = root / "artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)
    skill_cache_root = root / "skill-cache"
    skill_cache_root.mkdir(parents=True, exist_ok=True)

    # 多个服务都暴露 /healthz，端口重复会把另一个服务的存活误判成启动成功。
    (
        console_port, runtime_port, runtime2_port, worker_port,
        gateway_port, connector_port, llm_port,
    ) = distinct_free_ports(7)
    console_url = f"http://127.0.0.1:{console_port}"
    runtime_url = f"http://127.0.0.1:{runtime_port}"
    runtime2_url = f"http://127.0.0.1:{runtime2_port}"
    worker_url = f"http://127.0.0.1:{worker_port}"
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    connector_url = f"http://127.0.0.1:{connector_port}"
    llm_url = f"http://127.0.0.1:{llm_port}"

    base_env = _service_env(
        {
            **os.environ,
            "DATABASE_URL": database_url,
            "REDIS_URL": redis_url,
            "ARTIFACT_ROOT": str(artifact_root),
            "SKILL_CACHE_ROOT": str(skill_cache_root),
        }
    )

    processes: list[ServiceProcess] = []

    def spawn(name: str, module: str, port: int, **env: str) -> ServiceProcess:
        process = ServiceProcess(
            name=name,
            module=module,
            port=port,
            env={**base_env, **env},
            log_path=logs / f"{name}.log",
        )
        processes.append(process)
        return process

    llm_probe = spawn("llm-probe", "tests.e2e.openai_probe_app", llm_port)
    # Console 自己的两个下游地址，都必须显式指到本栈的进程上——否则会**安静地**走 `.env`
    # 里的默认端口（8000/8001），表现为莫名奇妙的 502 或"所有产物都取不到"：
    #   · `AGENT_RUNTIME_URL`：产物取件的归属校验经 runtime 的 `/internal/artifacts/{id}`
    #     （解析单点）。这是 console → runtime 的第一条调用边，在此之前从没被真正用到过。
    #   · `CONSOLE_PLATFORM_URL`：Console 用它拼**取件直链的基址**（终端用户点的那个 URL）。
    console = spawn(
        "console",
        "muad_console_platform.main",
        console_port,
        AGENT_RUNTIME_URL=runtime_url,
        AGENT_WORKER_URL=worker_url,
        CONSOLE_PLATFORM_URL=console_url,
    )
    # `IM_GATEWAY_URL` 必须显式指到**本栈**的 gateway。不设的话 runtime 会回落到 `.env` 里的
    # `http://127.0.0.1:8003` —— 那是**开发者本机的 dev 网关**，于是：
    #   ① 会话内交付打到了另一个实例（跨出了本栈的隔离库边界）；
    #   ② 那个实例跑的是它自己启动时的旧代码，回一个与本次改动无关的 422；
    #   ③ 排查方向全错——错误码看着像契约不匹配，实际是"打错了机器"。
    # 2026-10-03 实测踩到（TASK-010 的 S-06），worker 那条线一直是显式设的，runtime 这两条漏了。
    runtime = spawn(
        "runtime",
        "muad_agent_runtime.main",
        runtime_port,
        POD_NAME="e2e-runtime-1",
        CONSOLE_PLATFORM_URL=console_url,
        AGENT_WORKER_URL=worker_url,
        IM_GATEWAY_URL=gateway_url,
    )
    # TASK-030：第二 Runtime 实例（同一逻辑 Agent 可被任意实例承载）+ 真实 Worker 进程。
    # `POD_NAME` 让两个实例的 `instance_id`（= 记忆 job 的 lease_owner）可区分：
    # E-06 的 SIGKILL 接管要能指名"谁 claim、谁接管"，否则两个实例同主机名不可辨。
    runtime2 = spawn(
        "runtime-2",
        "muad_agent_runtime.main",
        runtime2_port,
        POD_NAME="e2e-runtime-2",
        CONSOLE_PLATFORM_URL=console_url,
        AGENT_WORKER_URL=worker_url,
        IM_GATEWAY_URL=gateway_url,
    )
    worker = spawn(
        "worker",
        "muad_agent_worker.main",
        worker_port,
        CONSOLE_PLATFORM_URL=console_url,
        AGENT_RUNTIME_URL=runtime_url,
        IM_GATEWAY_URL=gateway_url,
        DELIVERY_POLL_INTERVAL_SEC="1",
    )
    gateway_extra: dict[str, str] = dict(gateway_env or {})
    # 远程通道只在**真的起了 Connector** 时声明为路由面：没有 Connector 的栈（例如把 WECOM
    # 配成 webhook 通道的 S-07）若同时声明同名路由通道，注册表会因重名直接起不来。
    start_connector = bool(ws_probe_url and ws_ca_file)
    gateway = spawn(
        "gateway",
        "muad_im_gateway.main",
        gateway_port,
        CONSOLE_PLATFORM_URL=console_url,
        AGENT_RUNTIME_URL=runtime_url,
        AGENT_WORKER_URL=worker_url,
        # 请求面只路由：WECOM 的入站事件经 `im.inbound` 进来、出站经 `im.outbound` 出去。
        # Gateway 不拿 WS 地址/CA（那是 Connector 的连接凭据），也不注册任何 WS 适配器。
        GATEWAY_ROUTED_CHANNELS="WECOM" if start_connector else "",
        **gateway_extra,
    )
    # 真实的独立 Connector 进程（生产同构）：持有企微长连接、bot lease 与 reply store，
    # 入站写 `im.inbound`，出站消费 `im.outbound`。**只有给了真实 WS 探针才起**：没有探针时
    # 起 Connector 会让它按官方地址对真实企微发起连接（隔离验收不该出网）。
    connector: ServiceProcess | None = None
    if start_connector:
        connector = spawn(
            "connector",
            "muad_im_connector.main",
            connector_port,
            CONSOLE_PLATFORM_URL=console_url,
            AGENT_RUNTIME_URL=runtime_url,
            IM_GATEWAY_URL=gateway_url,
            CONNECTOR_OWNER_ID="e2e-connector-0",
            CONNECTOR_HANDLED_CHANNELS="WECOM",
            CONNECTOR_INBOUND_SHARDS="8",
            CONNECTOR_LEASE_TTL_SEC="5",
            CONNECTOR_LEASE_RENEW_SEC="1",
            BOT_SNAPSHOT_POLL_SEC="1",
            # 显式关闭 HTTP 探针：本栈要的是真实 WS 长连接（探针适配器是另一条验收路径）。
            CHANNEL_PROBE_URL="",
            WECOM_WS_URL=ws_probe_url,
            WECOM_WS_CA_FILE=ws_ca_file,
        )

    llm_probe.start()
    cleanup(database_url)
    # 入站交接经 Stream：先清掉上一栈留下的事件/消费组，否则会被本栈当成新消息消费。
    reset_redis_state(redis_url)
    seeded = seed_control(llm_url)
    # 新建隔离栈没有在途模型调用，显式完成初始化，避免首个请求等待维护节拍。
    if os.environ.get("MUAD_ACCEPTANCE_SHARED_DB") != "1":
        prepare_model_control(TENANT, redis_url=redis_url)
    # 与生产同构：把原先 env 注入的业务默认按本栈租户种一行平台设置（服务在此之后才起）。
    seed_platform_settings(database_url, TENANT, PLATFORM_SETTINGS_OVERRIDES)
    console.start()
    runtime.start()
    runtime2.start()
    worker.start()
    gateway.start()
    if connector is not None:
        connector.start()

    stack = GatewayStack(
        console_url=console_url,
        runtime_url=runtime_url,
        runtime2_url=runtime2_url,
        worker_url=worker_url,
        gateway_url=gateway_url,
        connector_url=connector_url,
        llm_url=llm_url,
        wecom_ws_url=ws_probe_url or "",
        artifact_root=artifact_root,
        tenant_id=seeded["tenant_id"],
        agent_id=seeded["agent_id"],
        platform_user_id=seeded["platform_user_id"],
        model_id=seeded["model_id"],
        bot_account_id=seeded["bot_account_id"],
        bot_id=seeded["bot_id"],
        bot_secret=seeded["bot_secret"],
        bound_external_user_id=seeded["bound_external_user_id"],
        unbound_external_user_id=seeded["unbound_external_user_id"],
        chat_id=seeded["chat_id"],
        webchat_entry_id=seeded["webchat_entry_id"],
        chat_token=seeded["chat_token"],
        processes={process.name: process for process in processes},
    )
    return stack, processes


def restart_process(process: ServiceProcess) -> None:
    """进程级断线/重启恢复：停止后按原 env/端口重新拉起并等待健康。"""
    process.stop()
    process.start()


def stop_gateway_stack(processes: list[ServiceProcess]) -> None:
    for process in reversed(processes):
        process.stop()


def _cleanup_statements() -> tuple[str, ...]:
    """channel_identity / bind_code 需先于 bot_account、platform_user 删除（FK 顺序）。

    WebChat 消息会写用户级通知（`channel_notification` 有指向 Run/feed 的外键），
    必须先于 `RUNTIME_CLEANUP` 的 run 行删除。
    """
    return (
        # 0023 受理策略投影是**平台设置的派生行**（`source_settings_revision` 单调追赶设置版本）。
        # 只清 `control.platform_setting` 而留下 policy 时，下一个栈重种 revision=1 的设置在
        # 每次准入都会 `AdmissionPolicyStaleError`（DB 里的 policy revision 更高）→ 重试耗尽后
        # `PLATFORM_SETTINGS_UNAVAILABLE`。实测：记忆套件临时插更高 revision 再删除后，其后每个
        # 模块的所有 Run 都失败（「整跑红、单跑绿」）。派生行必须随租户状态一起清。
        "DELETE FROM runtime.run_admission_counter WHERE tenant_id = :t",
        "DELETE FROM runtime.run_admission_policy WHERE tenant_id = :t",
        "DELETE FROM runtime.channel_notification WHERE tenant_id = :t",
        "DELETE FROM runtime.channel_notification_feed WHERE tenant_id = :t",
        # 显式会话（WebChat）会登记入口指针：conversation_id 是物理 FK，必须先于 conversation 删除。
        "DELETE FROM runtime.channel_conversation WHERE tenant_id = :t",
        *IM_CONTROL_CLEANUP,
        *CONTROL_CLEANUP,
        *RUNTIME_CLEANUP,
        *TASK_CLEANUP,
    )


async def _with_own_engine(factory: object) -> object:
    """用独立 engine 访问真实 PG：避免跨事件循环复用被缓存的 engine（验收栈多 loop）。"""
    from sqlalchemy import text  # noqa: F401  (供 factory 使用)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(SharedSettings().require_database_url())
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        return await factory(session_factory)  # type: ignore[operator]
    finally:
        await engine.dispose()


#: 清理事务可重试的 PG SQLSTATE：序列化失败与死锁（都由 PG 选一方回滚，重试可收敛）。
_PURGE_RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})


def _retryable_purge_error(exc: DBAPIError) -> bool:
    """外键竞态（IntegrityError）与死锁/序列化失败可重试；其余 DBAPI 错误照常抛。"""
    if isinstance(exc, IntegrityError):
        return True
    return getattr(exc.orig, "pgcode", None) in _PURGE_RETRYABLE_SQLSTATES


async def purge_tenant() -> None:
    """异步入口：供 async fixture 的 finally 使用（当前事件循环内直接访问真实 PG）。

    `test_recovery` / `test_b122_cleanup_*` 会在真实栈**仍存活**时主动 purge（验证"清理不留
    残留"），此时 Runtime/Gateway 仍可能并发写入：run_record 与 conversation 两条 DELETE
    之间落下的行会撞外键；两边持有对方需要的行锁时 PG 还会判死锁（栈在跑后台 job 时实测）。
    两类都是**预期竞态**，整段事务重试即可收敛（下一次 DELETE 会带走竞态写入的行），
    固定 3 次仍失败则照常抛错，不吞异常。
    """
    from sqlalchemy import text

    async def purge(session_factory: object) -> None:
        async with session_factory() as session:  # type: ignore[operator]
            async with session.begin():
                for statement in _cleanup_statements():
                    await session.execute(text(statement), {"t": TENANT})

    for attempt in range(3):
        try:
            await _with_own_engine(purge)
            return
        except DBAPIError as exc:
            if attempt == 2 or not _retryable_purge_error(exc):
                raise
            await asyncio.sleep(0.5 * (attempt + 1))


def cleanup(database_url: str) -> None:
    """同步入口（09 原语在独立事件循环访问真实 PG）。"""
    from sqlalchemy import text

    async def purge(factory: object) -> None:
        async with factory() as session:  # type: ignore[operator]
            async with session.begin():
                for statement in _cleanup_statements():
                    await session.execute(text(statement), {"t": TENANT})

    run_db(purge)


#: 每个栈启动前要清掉的 Redis 工作状态（Stream/去重/回复/租约）。
#:
#: Connector→Gateway 的入站是**异步交接**（Connector 写 `im.inbound`，Gateway 的 `im-ingress`
#: 消费组读）：Stream 与消费组都随 Redis DB 存活，于是本栈启动前已经躺在 Stream 里的事件
#: （上一个栈 teardown 前推送的、或 connector-only 套件只写不读的）会被本栈 Gateway 当成
#: **新消息**——在同一租户下建 Run、占会话，表现为「单跑绿、整跑红」。PG 每个栈都清，
#: Redis 的栈级工作状态同样要清；只删工作键，不碰其它键。
_STACK_REDIS_PATTERNS = (
    "muad:im.inbound:*",
    # 入站死信是栈级工作状态：不随 Redis 实例重建而消失（集群 db0 常驻），
    # 残留会让「死信为空」的断言在本地/复跑时假红。
    "muad:im:inbound:dead",
    "muad:im.outbound:*",
    "muad:im:outbound:result:*",
    "muad:im:dedupe:*",
    "muad:im:reply:*",
    "muad:connector:bot:*",
    "muad:connector:cmd:*",
    "muad:connector:inbound:*",
    "muad:connector:inbound-batch:*",
    "muad:connector:inbound-batch-member:*",
    "muad:connector:outbound-cursor:*",
)


def reset_redis_state(redis_url: str | None = None) -> None:
    """清掉栈级 IM 工作状态；`MUAD_ACCEPTANCE_SHARED_DB=1` 逃生阀下不清（可能是开发数据）。"""
    if os.environ.get("MUAD_ACCEPTANCE_SHARED_DB") == "1":
        return
    client = redis.Redis.from_url(redis_url or SharedSettings().require_redis_url())
    try:
        for pattern in _STACK_REDIS_PATTERNS:
            batch: list[bytes] = []
            for key in client.scan_iter(match=pattern, count=500):
                batch.append(key)
                if len(batch) >= 500:
                    client.delete(*batch)
                    batch.clear()
            if batch:
                client.delete(*batch)
    finally:
        client.close()


async def count_tenant_rows(table: str) -> int:
    """按租户统计真实行数（清理断言用）。"""
    from sqlalchemy import text

    async def count(session_factory: object) -> int:
        async with session_factory() as session:  # type: ignore[operator]
            result = await session.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"), {"t": TENANT}
            )
            return int(result.scalar() or 0)

    return int(await _with_own_engine(count) or 0)  # type: ignore[arg-type]


RUN_TERMINAL_STATUSES = ("COMPLETED", "FAILED", "CANCELLED")


async def latest_run_id() -> str | None:
    """最新一次 Run 的 id（按 `create_time` 取最后一行）。"""
    from sqlalchemy import text

    async def fetch(session_factory: object) -> str | None:
        async with session_factory() as session:  # type: ignore[operator]
            result = await session.execute(
                text(
                    "SELECT id::text FROM runtime.run_record WHERE tenant_id = :t "
                    "ORDER BY create_time DESC LIMIT 1"
                ),
                {"t": TENANT},
            )
            value = result.scalar()
            return None if value is None else str(value)

    return await _with_own_engine(fetch)  # type: ignore[return-value]


async def wait_for_new_run_terminal(*, previous_run_id: str | None, timeout: float = 120.0) -> str:
    """等**这次推送新建的** Run（id ≠ `previous_run_id`）跑到终态，返回状态。

    同步点**不能**写成「收到任意一条回复」：进度占位帧（`🔵 准备中`）在 Run 建立**之前**就发
    出来了（设计里的「提交准备」阶段），于是"收到回复"完全可能早于 Run 建立/跑完 —— 拿它当真，
    读到的要么是只有 `run.created` 的中间盘面，要么是**上一条用例留下的旧 Run**（假绿）。
    2026-10-04 CI：S-03 因此挂掉；本地机器快，0.3s 轮询窗口里 Run 早已跑完，所以只有 CI 会撞。
    """
    deadline = time.monotonic() + timeout
    status = "未知（未观察到新 Run）"
    while time.monotonic() < deadline:
        run_id = await latest_run_id()
        if run_id is not None and run_id != previous_run_id:
            status = await _latest_status_of(run_id)
            if status in RUN_TERMINAL_STATUSES:
                return status
        await asyncio.sleep(0.3)
    raise AssertionError(
        f"新 Run（≠{previous_run_id}）未在 {timeout}s 内到达终态，最后状态 {status!r}"
    )


async def _latest_status_of(run_id: str) -> str:
    from sqlalchemy import text

    async def fetch(session_factory: object) -> str:
        async with session_factory() as session:  # type: ignore[operator]
            result = await session.execute(
                text("SELECT status FROM runtime.run_record WHERE id = :r"), {"r": uuid.UUID(run_id)}
            )
            return str(result.scalar() or "")

    return await _with_own_engine(fetch)  # type: ignore[return-value]


async def wait_for_memory_background_idle(stack: GatewayStack, *, timeout: float = 120.0) -> None:
    """等本租户的记忆后台写入静止：无未终态的 consolidation job、无待确认的记忆中断。

    **为什么必须等**：Run 到终态后，Runtime 的记忆后台泵会 claim 这个 Run 的 consolidation
    job，收尾时向**该 Run 的会话**追加 `MEMORY_CONSOLIDATED`；`EventWriter._next_seq` 每次
    append 都 bump `conversation.update_time`（TASK-030 记录）。而 WS 推送不带 conversation_id，
    Runtime 按 `update_time` 最新会话解析（`_resolve_conversation`）——于是「刚 `/new` 出来的
    新会话」或「刚种下的会话」会在 job 收尾的那一瞬间被旧会话顶掉，下一次推送落回旧会话：
      · S-05：探针 `tool_once` 在旧会话历史里看到工具结果，不再调 `remember` → 等不到候选；
      · E-04：推送没命中那个 RUNNING 的种子会话 → 不返回 RUN_BUSY，而是新建 Run。
    这里等的是**有限**的收尾写入（job 终态与它的 append 在同一事务提交；待确认中断的过期
    清扫只对 WAITING 的 `MEMORY_CONFIRMATION` 再写），不是 sleep —— 条件满足后不会再有任何
    后台 append 抢走会话解析。
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(SharedSettings().require_database_url())

    async def quiet() -> bool:
        async with engine.connect() as connection:
            pending_jobs = await connection.scalar(
                text(
                    "SELECT count(*) FROM runtime.memory_consolidation_job"
                    " WHERE tenant_id = :t AND status IN ('PENDING', 'RUNNING', 'RETRY')"
                ),
                {"t": stack.tenant_id},
            )
            waiting = await connection.scalar(
                text(
                    "SELECT count(*) FROM runtime.run_interrupt"
                    " WHERE tenant_id = :t AND interrupt_type = 'MEMORY_CONFIRMATION'"
                    " AND status = 'WAITING'"
                ),
                {"t": stack.tenant_id},
            )
        return int(pending_jobs or 0) == 0 and int(waiting or 0) == 0

    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await quiet():
                return
            await asyncio.sleep(0.3)
    finally:
        await engine.dispose()
    raise AssertionError(
        f"记忆后台未在 {timeout}s 内静止：仍有未终态的 consolidation job 或待确认中断，"
        "此刻换会话会被后台 append 抢走会话解析"
    )
