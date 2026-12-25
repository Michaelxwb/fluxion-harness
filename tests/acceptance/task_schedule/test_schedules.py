"""[S-02][B-142] Scheduler→真实 Console resolve/grants/Artifact→PG→Worker 验收。"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.acceptance.capacity.execution_support import prepare_model_control

from .environment import MODEL_API_KEY, SCHEDULER_POLL_INTERVAL_SEC, LiveStack, run_db, seed_v2_schedule
from .test_delivery import _my_deliveries, _task_row, _wait

TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}


def _create_schedule(live_stack: LiveStack, http: httpx.Client, *, cron: str = "* * * * *") -> str:
    del http  # v2 创建入口是 Draft + 确认；本文件只验证调度事实，直接种真实行。
    # Workers are already polling. Only _make_due may start this test's fire,
    # after its grant/artifact preconditions have been committed.
    return seed_v2_schedule(
        live_stack, cron=cron, next_fire_at=datetime.now(UTC) + timedelta(days=1)
    )


def _make_due(live_stack: LiveStack, schedule_id: str) -> None:
    moment = datetime.now(UTC) - timedelta(seconds=1)

    async def update(factory: Any) -> None:
        async with factory() as session:
            await session.execute(
                text("UPDATE task.task_schedule SET next_fire_at = :m WHERE id = :id"),
                {"m": moment, "id": uuid.UUID(schedule_id)},
            )
            await session.commit()

    run_db(update)


def _schedule_row(live_stack: LiveStack, schedule_id: str) -> tuple[Any, ...]:
    async def query(factory: Any) -> Any:
        async with factory() as session:
            return (
                await session.execute(
                    text(
                        "SELECT status, next_fire_at, attention_reason, attention_since, config_version "
                        "FROM task.task_schedule WHERE id = :id"
                    ),
                    {"id": uuid.UUID(schedule_id)},
                )
            ).one()

    return cast(tuple[Any, ...], run_db(query))


def _schedule_tasks(live_stack: LiveStack, schedule_id: str) -> list[tuple[Any, ...]]:
    async def query(factory: Any) -> Any:
        async with factory() as session:
            return list(
                (
                    await session.execute(
                        text(
                            "SELECT id, status, skill_artifact_id, execution_snapshot_json, snapshot_hash, "
                            "error_code, left(error_message, 300) "
                            "FROM task.task_execution WHERE schedule_id = :id ORDER BY create_time"
                        ),
                        {"id": uuid.UUID(schedule_id)},
                    )
                ).all()
            )

    return cast(list[tuple[Any, ...]], run_db(query))


def _scheduler_diagnosis(live_stack: LiveStack, schedule_id: str) -> str:
    """失败时的裁决依据：schedule 行现状 + worker 日志尾部（调度循环的证据都在这里）。"""
    try:
        row = repr(_schedule_row(live_stack, schedule_id))
    except Exception as exc:  # noqa: BLE001 - 诊断路径不得掩盖原始失败
        row = f"<读取失败: {exc}>"
    logs = []
    for name in ("worker-1", "worker-2"):
        process = live_stack.processes.get(name)
        log_path = process.log_path if process is not None else None
        tail = "(无日志)" if log_path is None or not log_path.is_file() else (
            log_path.read_text(errors="replace")[-4000:]
        )
        logs.append(f"--- {name} log tail ---\n{tail}")
    return (
        f"schedule={schedule_id} tenant={live_stack.tenant_id} row={row}\n"
        + "\n".join(logs)
    )


def _wait_task(live_stack: LiveStack, schedule_id: str, timeout_sec: float = 60.0) -> tuple[Any, ...]:
    deadline = time.monotonic() + timeout_sec
    tasks = _schedule_tasks(live_stack, schedule_id)
    while not tasks and time.monotonic() < deadline:
        time.sleep(1.0)
        tasks = _schedule_tasks(live_stack, schedule_id)
    if not tasks:
        # 「60s 内没建 Task」单独看不出成因：行没更新、被暂停、调度循环抛错都会长这样。
        raise AssertionError(
            "Scheduler 必须在到期后创建 Task；" + _scheduler_diagnosis(live_stack, schedule_id)
        )
    return tasks[0]


def test_scheduler_diagnosis_includes_both_worker_logs(live_stack: LiveStack) -> None:
    diagnosis = _scheduler_diagnosis(live_stack, str(uuid.uuid4()))
    for name in ("worker-1", "worker-2"):
        assert live_stack.processes[name].log_path.is_file()
        assert f"--- {name} log tail ---\n(无日志)" not in diagnosis
        assert f"--- {name} log tail ---" in diagnosis


def test_s02_cron_fire_creates_single_task_with_current_artifact(
    live_stack: LiveStack, http: httpx.Client
) -> None:
    # cron 取「下一次触发在几小时之外」，而不是默认的每分钟。`_make_due` 只是把 `next_fire_at`
    # 拨到 1 秒前好让它**立刻 fire 一次**；但 fire 之后 `_advance` 会用
    # `_next_cron_fire(cron, moment)` 把槽位推到下一个。每分钟的 cron 于是把下一个槽位放在最近
    # 的一个整分上——下面那个 3 秒窗口一旦跨过整分，看到的就是第二次**合法**触发（不同
    # fire_time ⇒ 不同 idempotency_key，去重拦不住），表现为偶发假红（实测 1/20，且严格落在
    # 「`_make_due` 处于整分前约 3 秒内」这个窗口）。「同一 fire_time 只创建一个 Task」这条
    # 不变式不靠这里守：真实并发的
    # `tests/agent_worker/test_schedule_trigger.py::test_b115_two_schedulers_create_exactly_one_task`
    # 已经确定性钉住它（含 CREATED 事件唯一、next_fire_at 只推进一次）。
    schedule_id = _create_schedule(live_stack, http, cron="0 3 * * *")
    _make_due(live_stack, schedule_id)

    first = _wait_task(live_stack, schedule_id)
    time.sleep(3)
    tasks = _schedule_tasks(live_stack, schedule_id)
    assert len(tasks) == 1, f"同一 fire_time 只允许一个 Task: {tasks}"

    task_id, status, artifact_id, snapshot, snapshot_hash, _error_code, _error_message = first
    assert str(artifact_id)
    assert snapshot["skills"][0]["artifact_id"] == str(artifact_id)
    assert snapshot_hash.startswith("sha256:")
    assert "api_key" not in str(snapshot)

    async def task_row(factory: Any) -> Any:
        async with factory() as session:
            return (
                await session.execute(
                    text(
                        "SELECT trigger_type, schedule_id, status, finished_at FROM task.task_execution "
                        "WHERE id = :id"
                    ),
                    {"id": task_id},
                )
            ).one()

    trigger_type, linked_schedule, task_status, _ = run_db(task_row)
    assert trigger_type == "SCHEDULED"
    assert str(linked_schedule) == schedule_id
    assert task_status in TERMINAL | {"QUEUED", "RUNNING", "WAITING_EXTERNAL", "WAITING_HUMAN"}


async def _assert_no_credential_in_events_or_audits(
    factory: async_sessionmaker[AsyncSession], tenant: str, task_id: uuid.UUID,
) -> None:
    async with factory() as session:
        rows = await session.scalars(
            text(
                "SELECT to_jsonb(e) FROM task.task_event e WHERE tenant_id = :tenant "
                "UNION ALL SELECT to_jsonb(a) FROM runtime.model_invocation_audit a "
                "WHERE tenant_id = :tenant "
                "UNION ALL SELECT to_jsonb(t) FROM runtime.tool_call_audit t WHERE tenant_id = :tenant"
            ),
            {"tenant": tenant},
        )
        assert MODEL_API_KEY not in str(rows.all())
        calls = await session.scalars(
            text(
                "SELECT tool_name FROM runtime.tool_call_audit "
                "WHERE tenant_id = :tenant AND task_id = :task "
                "UNION ALL SELECT event_type FROM task.task_event "
                "WHERE tenant_id = :tenant AND entity_id = :task AND entity_type = 'EXECUTION' "
                "AND event_type = 'TOOL_CALL'"
            ),
            {"tenant": tenant, "task": task_id},
        )
        assert calls.all() == []


async def _set_declaration(
    factory: async_sessionmaker[AsyncSession], live_stack: LiveStack, enabled: bool,
) -> None:
    async with factory() as session, session.begin():
        params = {"tenant": live_stack.tenant_id, "skill": live_stack.skill_id}
        artifact, frontmatter = (await session.execute(
            text("SELECT a.id, a.frontmatter_json FROM control.skill_artifact a "
                 "JOIN control.skill s ON s.current_artifact_id = a.id "
                 "WHERE s.tenant_id = :tenant AND s.id = :skill FOR UPDATE OF a"),
            params,
        )).one()
        properties = frontmatter["invocation_contract"]["schema"]["properties"]
        if enabled:
            assert "api_key" not in properties
            properties["api_key"] = {"type": "string"}
        else:
            del properties["api_key"]
        await session.execute(
            text("UPDATE control.skill_artifact SET frontmatter_json = CAST(:doc AS jsonb) "
                 "WHERE id = :id AND skill_id = :skill"),
            {**params, "id": artifact, "doc": json.dumps(frontmatter)},
        )


def test_agent_turn_freezes_unused_owner_skill_and_delivers_once(
    live_stack: LiveStack, http: httpx.Client,
) -> None:
    prompt = f"Report status {uuid.uuid4().hex} without using any skills."
    prepare_model_control(live_stack.tenant_id)
    run_db(lambda factory: _set_declaration(factory, live_stack, True))
    try:
        schedule_id = seed_v2_schedule(live_stack, cron="0 3 * * *", agent_prompt=prompt)
        task_id, _, _, snapshot, *_ = _wait_task(live_stack, schedule_id)
        assert snapshot["mode"] == "AGENTIC"
        skill = next(s for s in snapshot["skills"] if s["skill_id"] == str(live_stack.skill_id))
        schema = skill["frontmatter"]["invocation_contract"]["schema"]
        assert schema["properties"]["api_key"] == {"type": "string"}
        assert _wait(lambda: _task_row(live_stack, str(task_id))["status"] in TERMINAL, 60)
        assert _task_row(live_stack, str(task_id))["status"] == "COMPLETED", (
            _schedule_tasks(live_stack, schedule_id)[0][5:]
        )
        assert _wait(lambda: _task_row(live_stack, str(task_id))["delivery_status"] == "DELIVERED", 60)
        assert len(_schedule_tasks(live_stack, schedule_id)) == 1
        assert _task_row(live_stack, str(task_id))["message_key"] == f"execution:{task_id}:final"
        deliveries = [
            item for item in _my_deliveries(live_stack, http)
            if item.get("external_conversation_id") == schedule_id
        ]
        assert [item["kind"] for item in deliveries] == ["active"]
        requests = http.get(f"{live_stack.llm_url}/requests").json()["requests"]
        assert any(prompt in str(request["messages"]) for request in requests)
        assert MODEL_API_KEY not in str((snapshot, requests))
        run_db(
            lambda factory: _assert_no_credential_in_events_or_audits(factory, live_stack.tenant_id, task_id)
        )
        for process in live_stack.processes.values():
            assert MODEL_API_KEY not in process.log_path.read_text(errors="replace")
    finally:
        run_db(lambda factory: _set_declaration(factory, live_stack, False))


def test_b142_current_artifact_change_only_affects_new_fire(
    live_stack: LiveStack, http: httpx.Client
) -> None:
    import hashlib
    import zipfile

    # 用远未来 cron，避免 `_make_due` 的第二轮在等待窗口内跨整分触发第三次合法 fire。
    schedule_id = _create_schedule(live_stack, http, cron="0 3 * * *")
    _make_due(live_stack, schedule_id)
    first = _wait_task(live_stack, schedule_id)
    # 第一次执行必须先收尾，再切 current Artifact / 拨第二次到期：慢环境下仍在 RUNNING 的
    # 第一次执行会触发并发策略，第二次触发被跳过，测试就只剩一行 Task。
    deadline = time.monotonic() + 60
    while first[1] not in TERMINAL and time.monotonic() < deadline:
        time.sleep(1.0)
        rows = _schedule_tasks(live_stack, schedule_id)
        if rows:
            first = rows[0]
    assert first[1] == "COMPLETED", first

    storage_key = f"skills/{live_stack.skill_id}/v2/skill.zip"
    package_path = live_stack.artifact_root / storage_key
    package_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package_path, "w") as archive:
        archive.writestr("scripts/main.py", 'print("{\\"version\\": 2}")\n')
    checksum = "sha256:" + hashlib.sha256(package_path.read_bytes()).hexdigest()

    async def publish_v2(factory: Any) -> Any:
        async with factory() as session:
            artifact_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO control.skill_artifact (id, skill_id, version, checksum, storage_key, "
                    "execution_mode, instructions, package_size, validation_status, frontmatter_json, "
                    "created_by, is_deleted) "
                    "SELECT :id, :skill_id, :version, :checksum, :storage_key, execution_mode, instructions, "
                    "package_size, validation_status, frontmatter_json, created_by, false "
                    "FROM control.skill_artifact "
                    "WHERE skill_id = :skill_id ORDER BY version LIMIT 1"
                ),
                {
                    "id": artifact_id,
                    "skill_id": live_stack.skill_id,
                    "version": f"2.0.0-{uuid.uuid4().hex[:8]}",
                    "checksum": checksum,
                    "storage_key": storage_key,
                },
            )
            await session.execute(
                text("UPDATE control.skill SET current_artifact_id = :id WHERE id = :skill_id"),
                {"id": artifact_id, "skill_id": live_stack.skill_id},
            )
            await session.commit()
            return artifact_id

    new_artifact = run_db(publish_v2)
    _make_due(live_stack, schedule_id)

    deadline = time.monotonic() + 60
    tasks = _schedule_tasks(live_stack, schedule_id)
    while len(tasks) < 2 and time.monotonic() < deadline:
        time.sleep(1.0)
        tasks = _schedule_tasks(live_stack, schedule_id)
    assert len(tasks) == 2, tasks
    assert str(tasks[0][2]) != str(new_artifact)
    assert str(tasks[1][2]) == str(new_artifact), "新触发必须采用 current Artifact"
    assert tasks[0][4] == first[4], "旧 Task 快照不得被后续变更改写"


def test_b142_revoked_grant_skips_with_reason_and_advances(
    live_stack: LiveStack, http: httpx.Client
) -> None:
    schedule_id = _create_schedule(live_stack, http)
    # Let both real schedulers poll before revoking: creation must not race an
    # admission or delivery that could replace the expected rejection reason.
    time.sleep(2 * SCHEDULER_POLL_INTERVAL_SEC + 0.1)
    assert _schedule_tasks(live_stack, schedule_id) == []

    async def revoke(factory: Any) -> None:
        async with factory() as session:
            await session.execute(
                text(
                    "UPDATE control.agent_access_grant SET is_deleted = true "
                    "WHERE agent_id = :agent_id AND user_id = :user_id"
                ),
                {"agent_id": live_stack.agent_id, "user_id": live_stack.platform_user_id},
            )
            await session.commit()

    run_db(revoke)
    _make_due(live_stack, schedule_id)

    deadline = time.monotonic() + 60
    row = _schedule_row(live_stack, schedule_id)
    while row[2] is None and time.monotonic() < deadline:
        time.sleep(1.0)
        row = _schedule_row(live_stack, schedule_id)
    status, next_fire_at, error_code, attention_since, config_version = row
    assert error_code == "GRANT_REVOKED", _scheduler_diagnosis(live_stack, schedule_id)
    assert attention_since is not None
    assert status == "NEEDS_ATTENTION"
    assert next_fire_at is None, "永久准入失败必须停下等待修复，不得继续空转"
    assert _schedule_tasks(live_stack, schedule_id) == [], "撤权后不得创建可执行 Task"
