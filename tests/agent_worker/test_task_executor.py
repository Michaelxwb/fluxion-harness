"""按 Task 冻结 Snapshot 执行 Skill 的 worker 执行器（B-112 / RULE-skill-001）。

真实边界：真实 NFS 目录 → emptyDir 本地缓存（checksum 校验 + READY）→ 真实 Skill
子进程执行。不 mock 文件系统，也不从 NFS 直接执行。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from muad_agent_core.sandbox import workspace_layout_from_settings
from muad_agent_worker.infrastructure.models.workspace import Workspace, WorkspaceLease
from muad_agent_worker.worker.assembly import build_workspace_store
from muad_agent_worker.worker.execution_outcomes import interpret_execution
from muad_agent_worker.worker.executor import SkillTaskExecutor, TaskExecutionError, platform_summary
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_contracts import TaskArtifactWriteResponse
from muad_contracts.platform_settings import TaskSettings
from muad_contracts.snapshot import snapshot_hash
from sqlalchemy import select

from agent_worker.conftest import TenantContext
from agent_worker.helpers import (
    _fill_execution_snapshot_contract,
    fetch_events,
    fetch_task,
    persist_task,
    run_worker_once,
)

SKILL_MAIN = (
    "import json, sys\n"
    "payload = json.loads(sys.stdin.read() or '{}')\n"
    "print(json.dumps({'echo': payload, 'skill': 'policy_check'}))\n"
)

STORAGE_KEY = "skills/policy_check.zip"
ARTIFACT_ID = "7f4a3c1e-0000-4000-8000-000000000001"
ARTIFACT_UUID = uuid.UUID(ARTIFACT_ID)


def _build_skill_zip(root: Path, *, body: str = SKILL_MAIN) -> str:
    """在 NFS 根下放一个技能包，返回其 sha256 校验和。"""
    with tempfile.TemporaryDirectory() as staging:
        package = Path(staging)
        (package / "scripts").mkdir()
        (package / "scripts" / "main.py").write_text(body, encoding="utf-8")
        archive_path = root / STORAGE_KEY
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.write(package / "scripts" / "main.py", "scripts/main.py")
    return "sha256:" + hashlib.sha256((root / STORAGE_KEY).read_bytes()).hexdigest()


class CountingStore(NfsArtifactStore):
    """统计 NFS 读取次数，用来观测 singleflight。"""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.resolve_calls = 0

    def resolve(self, storage_key: str) -> Path:
        self.resolve_calls += 1
        return super().resolve(storage_key)


def _caches(tmp: Path) -> tuple[CountingStore, SkillArtifactCache]:
    store = CountingStore(tmp / "nfs")
    store.root.mkdir(parents=True, exist_ok=True)
    return store, SkillArtifactCache(store, tmp / "cache")


def _snapshot(
    checksum: str, *, storage_key: str = STORAGE_KEY, skill_id: str = "skill-1"
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "agent": {"key": "agent"},
        "model": {"key": "model"},
        "skills": [
            {
                "skill_id": skill_id,
                "artifact_id": ARTIFACT_ID,
                "key": "policy_check",
                "version": "1",
                "checksum": checksum,
                "storage_key": storage_key,
                "execution_mode": "ASYNC",
            }
        ],
        "mcp": [],
        "prompt_template_version": "v1",
        "budget": {"max_tokens": 1024, "execution_timeout_sec": TaskSettings().execution_timeout_sec},
    }


async def test_existing_workspace_finishes_once_with_quota(
    tenant: TenantContext, tmp_path: Path,
) -> None:
    settings = tenant.settings.model_copy(update={
        "workspace_root": str(tmp_path / "workspaces"), "sandbox_mode": "dev-unsafe", "env": "dev",
    })
    user, agent, skill = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    data = workspace_layout_from_settings(settings).data_dir(
        tenant_id=tenant.tenant_id, user_id=str(user), agent_id=str(agent),
    )
    data.mkdir(parents=True)
    (data / "sample.bin").write_bytes(bytes(4096))
    row = Workspace(tenant_id=tenant.tenant_id, user_id=user, agent_id=agent, size_bytes=4096, file_count=1)
    async with tenant.session_factory() as session, session.begin():
        session.add(row)

    artifacts, cache = _caches(tmp_path)
    snap = _snapshot(_build_skill_zip(artifacts.root), skill_id=str(skill))
    values = dict(
        tenant_id=tenant.tenant_id, actor_user_id=user, agent_id=agent, execution_snapshot_json=snap,
    )
    _fill_execution_snapshot_contract(values)
    task = await persist_task(
        tenant, **values, skill_id=skill, skill_artifact_id=ARTIFACT_UUID,
        skill_execution_mode="ASYNC", snapshot_hash=snapshot_hash(snap),
    )
    store = build_workspace_store(settings, tenant.session_factory)
    executor = SkillTaskExecutor(cache, workspace_store=store, settings=settings)
    assert await run_worker_once(tenant, executor) == task.id
    done = await fetch_task(tenant, task.id)
    assert (done.status, done.attempt, done.lease_owner, done.lease_until) == ("COMPLETED", 1, None, None)
    assert done.result_json == {"echo": {"customers": ["A"]}, "skill": "policy_check"}
    assert snapshot_hash(done.execution_snapshot_json) == done.snapshot_hash
    assert [e.event_type for e in await fetch_events(tenant, task.id)] == ["CLAIMED", "COMPLETED"]
    async with tenant.session_factory() as session:
        current = await session.get(Workspace, row.id)
        assert current is not None and current.last_access_time > row.last_access_time
        assert (current.state, current.size_bytes, current.file_count) == ("ACTIVE", 4096, 1)
        leases = select(WorkspaceLease).filter_by(workspace_id=row.id, is_deleted=False)
        assert await session.scalar(leases) is None


async def test_executes_frozen_artifact_from_local_ready_cache(
    tenant: TenantContext,
) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root)

        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
            input_json={"customers": ["A"]},
        )

        outcome = await SkillTaskExecutor(cache).execute(task)

    assert outcome["status"] == "SUCCEEDED", outcome
    assert outcome["result"]["echo"] == {"customers": ["A"]}
    assert outcome["result"]["skill"] == "policy_check"


async def test_execution_path_is_local_cache_not_nfs(tenant: TenantContext) -> None:
    """执行目录必须是本地 READY 缓存，不能是 NFS 挂载路径。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root)
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
        )

        ready_dir = await cache.ensure(
            artifact_id=ARTIFACT_ID, storage_key=STORAGE_KEY, checksum=checksum
        )
        outcome = await SkillTaskExecutor(cache).execute(task)

        assert (ready_dir / "READY").is_file()
        assert str(ready_dir.resolve()).startswith(str((tmp / "cache").resolve()))
        assert not str(ready_dir.resolve()).startswith(str(store.root))

    assert outcome["status"] == "SUCCEEDED"


async def test_checksum_mismatch_is_rejected(tenant: TenantContext) -> None:
    """校验和不匹配必须拒绝执行，且不产生 READY 目录。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        _build_skill_zip(store.root)
        wrong = "sha256:" + "0" * 64
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(wrong),
        )

        with pytest.raises(TaskExecutionError) as excinfo:
            await SkillTaskExecutor(cache).execute(task)

    assert excinfo.value.code == "SKILL_ARTIFACT_INTEGRITY_ERROR"


async def test_same_checksum_concurrent_prepare_is_singleflight(
    tenant: TenantContext,
) -> None:
    """同一 checksum 并发首次加载只解包一次。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root)
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
        )
        executor = SkillTaskExecutor(cache)

        outcomes = await asyncio.gather(*(executor.execute(task) for _ in range(5)))

    assert all(item["status"] == "SUCCEEDED" for item in outcomes)
    assert store.resolve_calls == 1, f"NFS 被读取 {store.resolve_calls} 次，singleflight 失效"


async def test_unknown_artifact_is_rejected(tenant: TenantContext) -> None:
    """NFS 上不存在该 storage_key 时明确失败，而不是静默跑空。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        _store, cache = _caches(tmp)
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot("sha256:" + "a" * 64, storage_key="skills/missing.zip"),
        )

        with pytest.raises(TaskExecutionError) as excinfo:
            await SkillTaskExecutor(cache).execute(task)

    assert excinfo.value.code == "SKILL_ARTIFACT_UNAVAILABLE"


async def test_missing_frozen_skill_in_snapshot_is_rejected(tenant: TenantContext) -> None:
    """快照里没有冻结的 skill 条目时拒绝执行（不允许回退到 current 定义）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        _store, cache = _caches(tmp)
        snapshot = _snapshot("sha256:" + "a" * 64)
        snapshot["skills"] = []
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=snapshot,
        )

        with pytest.raises(TaskExecutionError) as excinfo:
            await SkillTaskExecutor(cache).execute(task)

    assert excinfo.value.code == "SKILL_SNAPSHOT_MISSING"


async def test_failing_skill_reports_failure(tenant: TenantContext) -> None:
    """技能进程非零退出时返回 FAILED，而不是抛出未分类异常。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root, body="import sys\nsys.exit(3)\n")
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
        )

        outcome = await SkillTaskExecutor(cache).execute(task)

    assert outcome["status"] == "FAILED"
    assert outcome["exit_code"] == 3


async def test_child_env_does_not_leak_secrets(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子进程环境只放 allowlist，模型密钥等不出现在技能进程里。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        body = (
            "import json, os, sys\n"
            "print(json.dumps({'has_key': 'MODEL_API_KEY' in os.environ}))\n"
        )
        checksum = _build_skill_zip(store.root, body=body)
        monkeypatch.setenv("MODEL_API_KEY", "sk-secret")
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
        )

        outcome = await SkillTaskExecutor(cache).execute(task)

    assert outcome["status"] == "SUCCEEDED", outcome
    assert outcome["result"]["has_key"] is False
    assert "sk-secret" not in json.dumps(outcome)


async def test_executes_skill_matching_task_artifact_not_first_entry(
    tenant: TenantContext,
) -> None:
    """快照里有多个 Skill 时按 skill_artifact_id 选中目标，不能取第一个。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root)
        snapshot = _snapshot(checksum)
        decoy = dict(snapshot["skills"][0])  # type: ignore[index]
        decoy.update(
            artifact_id=str(uuid.uuid4()),
            key="other_skill",
            storage_key="skills/other.zip",
            checksum="sha256:" + "b" * 64,
        )
        snapshot["skills"] = [decoy, snapshot["skills"][0]]  # type: ignore[index]
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=snapshot,
        )

        outcome = await SkillTaskExecutor(cache).execute(task)

    assert outcome["status"] == "SUCCEEDED", outcome
    assert outcome["result"]["skill"] == "policy_check"


async def test_snapshot_without_task_artifact_is_rejected(tenant: TenantContext) -> None:
    """快照里只有别的 Skill 时拒绝执行，而不是执行错对象。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        _store, cache = _caches(Path(tmpdir))
        task = await persist_task(
            tenant,
            skill_artifact_id=uuid.uuid4(),
            execution_snapshot_json=_snapshot("sha256:" + "a" * 64),
        )

        with pytest.raises(TaskExecutionError) as excinfo:
            await SkillTaskExecutor(cache).execute(task)

    assert excinfo.value.code == "SKILL_SNAPSHOT_MISSING"


async def test_skill_receives_task_context_env(tenant: TenantContext) -> None:
    """Skill 通过环境变量拿到 task_id/幂等键/attempt/上轮 external_ref，用于副作用防重与轮询续接。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        body = (
            "import json, os, sys\n"
            "print(json.dumps({key: os.environ.get(key) for key in "
            "('MUAD_TASK_ID', 'MUAD_TASK_IDEMPOTENCY_KEY', "
            "'MUAD_TASK_ATTEMPT', 'MUAD_TASK_EXTERNAL_REF')}))\n"
        )
        checksum = _build_skill_zip(store.root, body=body)
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
            idempotency_key="run:r1:skill:policy_check:abc",
            attempt=2,
            wait_payload_json={"external_ref": {"external_task_id": "ext-7"}},
        )

        outcome = await SkillTaskExecutor(cache).execute(task)

    result = outcome["result"]
    assert result["MUAD_TASK_ID"] == str(task.id)
    assert result["MUAD_TASK_IDEMPOTENCY_KEY"] == "run:r1:skill:policy_check:abc"
    assert result["MUAD_TASK_ATTEMPT"] == "2"
    assert json.loads(result["MUAD_TASK_EXTERNAL_REF"]) == {"external_task_id": "ext-7"}


EMPTY_OBJECT_MAIN = (
    "import json, sys\n"
    "json.loads(sys.stdin.read() or '{}')\n"
    "print(json.dumps({}))\n"
)


async def test_empty_structured_result_is_not_replaced_by_stdout(tenant: TenantContext) -> None:
    """脚本打印 `{}` 是**合法的结构化结果**，不得被 stdout 兜底覆盖成 `{"text": "{}"}`。

    `SkillTaskExecutor` 造执行载荷时曾用**真值判断**（`dict(result.result) if result.result else None`），
    falsy 的 `{}` 因此被折成 `None`；随后 `interpret_execution` 的 stdout 兜底就把 `"{}"` 当文本结果
    顶上——于是"空对象优先于 stdout"这条保证**只在单独调 `interpret_execution` 时才成立**，
    生产后台路径上不成立。判据用 `is not None`：`{}` 是"有结果且为空"，与"没有结果"是两件事。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root, body=EMPTY_OBJECT_MAIN)

        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
            input_json={},
        )
        outcome = await SkillTaskExecutor(cache).execute(task)

    assert outcome["result"] == {}, f"空对象在造载荷时就被折成了空结果：{outcome['result']!r}"
    assert outcome["stdout"].strip() == "{}", "夹具要求脚本确实打印了 {}"

    parsed = interpret_execution(outcome, now=datetime.now(UTC))

    assert parsed.result == {}, f"空对象被 stdout 兜底覆盖：{parsed.result!r}"


def test_skill_artifact_unavailable_is_a_deterministic_failure() -> None:
    """cache miss + store unavailable 是确定性失败，不得落成 TASK_RESULT_UNVERIFIED。

    `SKILL_ARTIFACT_INTEGRITY_ERROR` 早已在 NON_RETRYABLE_CODES；同族的
    `SKILL_ARTIFACT_UNAVAILABLE` 漏登记时，非幂等任务的 retry_safety 会把明确的
    artifact 失败误归为「外部副作用待核实」（2026-10-24 DFX E-03 实测）。
    """
    error = TaskExecutionError("SKILL_ARTIFACT_UNAVAILABLE", "artifact unavailable")
    assert error.retryable is False


def test_frozen_execution_timeout_caps_one_skill_run() -> None:
    """单次上限从 Task 快照读取，并被 Task deadline 剩余时间夹住。"""
    from datetime import timedelta
    from types import SimpleNamespace

    executor = SkillTaskExecutor(object(), executor=object())
    snapshot = {"budget": {"execution_timeout_sec": 1200}}
    far = SimpleNamespace(deadline_at=datetime.now(UTC) + timedelta(seconds=7200),
                          execution_snapshot_json=snapshot)
    near = SimpleNamespace(deadline_at=datetime.now(UTC) + timedelta(seconds=10),
                           execution_snapshot_json=snapshot)

    assert executor._execution_timeout(far) == 1200
    assert 0 < executor._execution_timeout(near) <= 10


def test_missing_frozen_execution_timeout_is_a_non_retryable_snapshot_error() -> None:
    from datetime import timedelta
    from types import SimpleNamespace

    executor = SkillTaskExecutor(object(), executor=object())
    task = SimpleNamespace(deadline_at=datetime.now(UTC) + timedelta(hours=1),
                           execution_snapshot_json={"budget": {}})
    with pytest.raises(TaskExecutionError) as raised:
        executor._execution_timeout(task)
    assert raised.value.code == "SKILL_SNAPSHOT_MISSING"
    assert raised.value.retryable is False


FILE_OUTPUT_MAIN = (
    "import json, os, pathlib, sys\n"
    "out = pathlib.Path(os.environ['SKILL_OUTPUT_DIR'])\n"
    "out.mkdir(parents=True, exist_ok=True)\n"
    "(out / 'report.txt').write_text('hello', encoding='utf-8')\n"
    "print(json.dumps({'ok': True}))\n"
)


class _RecordingArtifacts:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def write_from_workspace(self, **kwargs: Any) -> TaskArtifactWriteResponse:
        self.calls.append(kwargs)
        return TaskArtifactWriteResponse(
            artifact_id=uuid.uuid4(),
            version="1",
            checksum=str(kwargs["checksum"]),
        )


async def test_skill_outputs_are_registered_as_task_artifacts(tenant: TenantContext) -> None:
    """SKILL_OUTPUT_DIR 的用户文件要登记到 Task-owned OUTPUT，任务中心才看得到产物。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        store, cache = _caches(tmp)
        checksum = _build_skill_zip(store.root, body=FILE_OUTPUT_MAIN)
        artifacts = _RecordingArtifacts()
        task = await persist_task(
            tenant,
            skill_artifact_id=ARTIFACT_UUID,
            execution_snapshot_json=_snapshot(checksum),
            input_json={},
        )

        outcome = await SkillTaskExecutor(cache, artifacts=artifacts).execute(task)  # type: ignore[arg-type]

    assert outcome["status"] == "SUCCEEDED", outcome
    assert outcome["outputs"][0]["relative_path"] == "report.txt"
    assert len(artifacts.calls) == 1
    call = artifacts.calls[0]
    assert call["tenant_id"] == task.tenant_id
    assert call["task_execution_id"] == task.id
    assert call["origin"] == "SKILL"
    assert call["relative_path"] == "report.txt"
    assert call["media_type"] == "text/plain"
    assert call["size"] == 5
    assert call["checksum"].startswith("sha256:")
    assert "base_version" not in call
    assert "content" not in call


def test_worker_platform_summary_keeps_empty_report_and_bounds_detail() -> None:
    assert platform_summary({"platforms": [None]}) == "platform_sessions: "
    detail = {"http_status": 409, "message": "文" * 81}
    failed = {"key": "a", "available": False, "error": {"code": "X", "detail": detail}}
    assert platform_summary({"platforms": [failed]}) == "platform_sessions: a=X(http=409) " + "文" * 80
    assert len(platform_summary({"platforms": [failed] * 4})) == 300
