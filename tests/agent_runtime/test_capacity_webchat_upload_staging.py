"""B-253 / B-02：[integration] 上传登记与 Run 独立不可变制品（design §3.3/§3.4/§3.6）。

真实边界（不 mock 存储或租约）：

- **真实 PostgreSQL**：隔离租户的 `runtime.channel_upload` / `artifact` / `run_record` /
  `run_submission` / `canonical_event`（只增删本租户的行）；
- **真实共享文件系统**：临时 `ARTIFACT_ROOT` 下写真实暂存字节、校验真实 sha256、
  原子硬链接发布 Run 自己的键、清理真实删除暂存文件；
- **真实 RunService 受理路径**：幂等重放、暂存 TTL、归属核验与 Run 制品发布都在真实事务里；
  只有模型调用与定义解析是进程内替身（本任务不验证真实模型执行）。

关键断言（契约逐项）：

1. 登记：TTL 来自 `webchat.upload_staging_ttl_sec`、tenant/user/entry 归属受控、大小边界与
   既有附件门控一致；重复登记同键显式冲突；任意路径/坏校验和被拒；登记行不是 artifact 行。
2. 受理：跨租户 `COMMON_NOT_FOUND`、同租户越权 `FORBIDDEN`、过期 `UPLOAD_EXPIRED`、
   数量超限 `ATTACHMENT_COUNT_EXCEEDED`、空正文且无附件 `COMMON_VALIDATION_ERROR`、纯附件放行。
3. **Run 独立不可变制品**：受理为每个 Run 发布自己的 `storage_key`（≠暂存键），内容与
   checksum 不可变；同一上传被多个 Run 引用时各自独立；暂存/另一 Run 的清理不删当前字节。
4. **幂等重放先查已受理结果**：暂存过期（甚至字节已被清理）后重放同键同指纹仍回原 Run；
   只有未受理的新提交才校验暂存 TTL/内容。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.channel_retention import cleanup_staging_uploads
from muad_agent_runtime.application.channel_uploads import (
    ChannelUploadLimits,
    cleanup_expired_staging,
    register_staged_upload,
    resolve_message_uploads,
    run_artifact_storage_key,
    upload_limits_from_settings,
)
from muad_agent_runtime.application.executor import ExecutorFactory
from muad_agent_runtime.application.run_service import RunService, RunStart
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    ChannelUpload,
    RunRecord,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ChannelContext, MessageInput, RunRequest
from muad_contracts.platform_settings import WebchatSettings, parse_platform_settings

from agent_runtime.conftest import FakeResolveClient, TenantContext
from agent_runtime.test_capacity_webchat_upload_runtime_api import (
    RUNTIME_PURGE_ORDER,
    _expire_upload,
    _snapshot,
    _upload_row,
    _UploadSettings,
    _write_staged_bytes,
)
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration

INSTANCE_ID = "instance-b253"
WAIT_TIMEOUT_SEC = 30.0
DOC_BYTES = b"%PDF-1.7 staged webchat upload bytes"
DOC_CHECKSUM = "sha256:" + hashlib.sha256(DOC_BYTES).hexdigest()
DEFAULT_LIMITS = ChannelUploadLimits(
    upload_max_bytes=50 * 1024 * 1024, upload_max_per_message=5, staging_ttl_sec=86_400,
)


# --------------------------------------------------------------------------------------
# 隔离租户、真实文件与真实受理驱动
# --------------------------------------------------------------------------------------


@pytest.fixture
async def staging_tenant(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[TenantContext, Path]]:
    """隔离租户 + 隔离 artifact root（真实文件；不触碰共享 dev 目录）。"""
    root = tmp_path / "artifacts"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ARTIFACT_ROOT", str(root))
    try:
        yield tenant, root
    finally:
        await _purge_staging(tenant.tenant_id)


async def _purge_staging(tenant_id: str) -> None:
    async with get_session_factory().begin() as session:
        for table in RUNTIME_PURGE_ORDER:
            await session.execute(
                sa.text(f"DELETE FROM runtime.{table} WHERE tenant_id = :tenant_id"), {"tenant_id": tenant_id},
            )


async def _register(
    tenant: TenantContext,
    root: Path,
    *,
    data: bytes = DOC_BYTES,
    storage_key: str | None = None,
    entry_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    limits: ChannelUploadLimits | None = None,
    kind: str = "DOCUMENT",
    media_type: str = "application/pdf",
    filename: str | None = "报告.pdf",
    size: int | None = None,
    checksum: str | None = None,
    write_file: bool = True,
) -> ChannelUpload:
    key = storage_key if storage_key is not None else f"webchat/staging/{uuid.uuid4().hex}"
    actual_checksum = (
        _write_staged_bytes(root, key, data) if write_file else "sha256:" + hashlib.sha256(data).hexdigest()
    )
    async with get_session_factory()() as session:
        row = await register_staged_upload(
            session,
            tenant_id=tenant.tenant_id,
            user_id=user_id or tenant.platform_user_id,
            entry_id=entry_id,
            storage_key=key,
            kind=kind,
            media_type=media_type,
            checksum=checksum if checksum is not None else actual_checksum,
            filename=filename,
            size=len(data) if size is None else size,
            limits=limits or DEFAULT_LIMITS,
        )
        await session.commit()
        return row


async def _resolve(
    tenant: TenantContext,
    *,
    entry_id: uuid.UUID,
    upload_ids: Sequence[uuid.UUID],
    text: str = "看看附件",
    user_id: uuid.UUID | None = None,
    limits: ChannelUploadLimits | None = None,
) -> tuple[ChannelUpload, ...]:
    async with get_session_factory()() as session:
        return await resolve_message_uploads(
            session,
            tenant_id=tenant.tenant_id,
            user_id=user_id or tenant.platform_user_id,
            entry_id=entry_id,
            text=text,
            upload_ids=list(upload_ids),
            limits=limits or DEFAULT_LIMITS,
        )


async def _seed_conversation(
    tenant: TenantContext,
    *,
    entry_id: uuid.UUID | None,
    user_id: uuid.UUID | None = None,
) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO runtime.conversation"
                " (id, tenant_id, user_id, agent_id, status, last_seq, channel_account_id)"
                " VALUES (:id, :tenant_id, :user_id, :agent_id, 'ACTIVE', 0, :entry_id)"
            ).bindparams(
                id=conversation_id,
                tenant_id=tenant.tenant_id,
                user_id=user_id or tenant.platform_user_id,
                agent_id=tenant.agent_id,
                entry_id=entry_id,
            )
        )
        await session.commit()
    return conversation_id


def _request(
    tenant: TenantContext,
    *,
    conversation_id: uuid.UUID,
    entry_id: uuid.UUID,
    upload_ids: Sequence[uuid.UUID] = (),
    text: str = "看看附件",
    message_id: str | None = None,
    user_id: uuid.UUID | None = None,
) -> RunRequest:
    return RunRequest(
        agent_id=tenant.agent_id,
        platform_user_id=user_id or tenant.platform_user_id,
        conversation_id=conversation_id,
        channel=ChannelContext(
            type="WEBCHAT", entry_id=entry_id, bot_id=f"bot-{entry_id.hex[:8]}", external_user_id="web-1"
        ),
        message=MessageInput(
            id=message_id or f"msg-{uuid.uuid4()}",
            text=text,
            upload_ids=list(upload_ids),
        ),
    )


async def _start_run(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
    supervisor: ExecutionSupervisor,
    request: RunRequest,
    *,
    root: Path,
    key: str | None = None,
) -> RunStart:
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            INSTANCE_ID,
            _UploadSettings(),
            executor_factory=executor_factory,
            supervisor=supervisor,
            artifact_root=str(root),
        )
        return await service.start(request, tenant.tenant_id, idempotency_key=key)


async def _drain(*starts: RunStart) -> None:
    for started in starts:
        async with asyncio.timeout(WAIT_TIMEOUT_SEC):
            async for _ in started.events:
                pass


async def _rejects(start_coro: Awaitable[object]) -> AppError:
    with pytest.raises(AppError) as raised:
        await start_coro
    return raised.value


async def _artifact_rows(tenant_id: str) -> list[Artifact]:
    async with get_session_factory()() as session:
        return list(
            (
                await session.execute(
                    sa.select(Artifact).where(Artifact.tenant_id == tenant_id).order_by(Artifact.create_time)
                )
            ).scalars()
        )


async def _run_count(tenant_id: str) -> int:
    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(RunRecord).where(RunRecord.tenant_id == tenant_id)
        )
    return int(count or 0)


async def _soft_delete_upload(upload_id: uuid.UUID) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            sa.text("UPDATE runtime.channel_upload SET is_deleted = true WHERE id = :upload_id"),
            {"upload_id": upload_id},
        )
        await session.commit()


# --------------------------------------------------------------------------------------
# B-253 断言 1 / B-02：登记（TTL、归属、边界、不可变登记行）
# --------------------------------------------------------------------------------------


async def test_registration_records_attribution_and_ttl_without_artifact_rows(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()

    row = await _register(tenant, root, entry_id=entry)

    assert row.tenant_id == tenant.tenant_id
    assert row.user_id == tenant.platform_user_id
    assert row.entry_id == entry
    assert row.kind == "DOCUMENT"
    assert row.media_type == "application/pdf"
    assert row.checksum == DOC_CHECKSUM
    assert row.size == len(DOC_BYTES)
    assert row.filename == "报告.pdf"
    assert row.is_deleted is False
    ttl = (row.expires_at - row.create_time).total_seconds()
    assert 86_400 <= ttl <= 86_410, "TTL 来自 webchat.upload_staging_ttl_sec（默认 86400 秒）"
    assert (root / row.storage_key).read_bytes() == DOC_BYTES, "暂存字节由渠道写入共享存储"
    assert await _artifact_rows(tenant.tenant_id) == [], "运行前的暂存上传不是 artifact 行"


async def test_registration_rejects_unsafe_keys_bad_checksum_and_oversize(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    limits = replace(DEFAULT_LIMITS, upload_max_bytes=len(DOC_BYTES))

    attempt = partial(_register, tenant, root, entry_id=entry, limits=limits)
    invalid = ErrorCode.COMMON_VALIDATION_ERROR
    assert (await _rejects(attempt(storage_key="../escape/1"))).code == invalid
    assert (await _rejects(attempt(storage_key="/absolute/1", write_file=False))).code == invalid
    assert (await _rejects(attempt(storage_key="", write_file=False))).code == invalid
    assert (await _rejects(attempt(checksum="sha256:NOT-A-DIGEST", write_file=False))).code == invalid
    assert (await _rejects(attempt(kind="VIDEO"))).code == invalid
    assert (await _rejects(attempt(media_type="not-a-mime"))).code == invalid
    assert (await _rejects(attempt(size=0))).code == invalid
    assert (await _rejects(attempt(write_file=False))).code == ErrorCode.UPLOAD_EXPIRED
    assert (await _rejects(attempt(size=len(DOC_BYTES) - 1))).code == ErrorCode.COMMON_CONFLICT
    too_large = await _rejects(attempt(size=len(DOC_BYTES) + 1))
    assert too_large.code == ErrorCode.ATTACHMENT_TOO_LARGE
    # 文案模板带 {limit}：必须回传单文件上限，否则用户看到未渲染的占位符
    assert too_large.message_args == {"limit": limits.upload_max_bytes}

    # 恰好等于上限是允许的（边界值语义与既有附件门控一致）
    exact = await attempt(size=len(DOC_BYTES), data=DOC_BYTES)
    assert exact.size == len(DOC_BYTES)
    async with get_session_factory()() as session:
        total = await session.scalar(
            sa.select(sa.func.count())
            .select_from(ChannelUpload)
            .where(ChannelUpload.tenant_id == tenant.tenant_id)
        )
    assert int(total or 0) == 1, "拒绝路径不得留下登记行"


async def test_duplicate_registration_conflicts_but_other_tenants_reuse_the_key(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    key = f"webchat/staging/{uuid.uuid4().hex}"
    await _register(tenant, root, entry_id=entry, storage_key=key)

    duplicate = _register(tenant, root, entry_id=entry, storage_key=key, write_file=False, checksum=DOC_CHECKSUM)
    assert (await _rejects(duplicate)).code == ErrorCode.COMMON_CONFLICT, "同租户活跃暂存键重复登记必须显式冲突"

    # 活跃唯一是 (tenant_id, storage_key)：另一个租户的同一键不冲突
    foreign = TenantContext(
        tenant_id=f"test-{uuid.uuid4()}", agent_id=uuid.uuid4(), platform_user_id=uuid.uuid4()
    )
    try:
        foreign_row = await _register(foreign, root, entry_id=uuid.uuid4(), storage_key=key)
        assert foreign_row.tenant_id == foreign.tenant_id
    finally:
        await _purge_staging(foreign.tenant_id)


async def test_upload_limits_follow_webchat_settings(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    _, _ = staging_tenant
    settings = parse_platform_settings(
        {"webchat": {"upload_max_bytes": 1024, "upload_max_per_message": 2, "upload_staging_ttl_sec": 120}}
    )
    limits = upload_limits_from_settings(settings.webchat)
    assert limits == ChannelUploadLimits(
        upload_max_bytes=1024, upload_max_per_message=2, staging_ttl_sec=120
    )
    defaults = upload_limits_from_settings(parse_platform_settings(None).webchat)
    assert defaults.upload_max_bytes == 50 * 1024 * 1024
    assert defaults.upload_max_per_message == 5
    assert defaults.staging_ttl_sec == 86_400


# --------------------------------------------------------------------------------------
# B-02：受理核属（未授权/过期/数量/空正文/纯附件）
# --------------------------------------------------------------------------------------


async def test_admission_rejects_cross_tenant_forbidden_and_soft_deleted(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    valid = (await _register(tenant, root, entry_id=entry)).id
    other = (await _register(tenant, root, entry_id=entry, user_id=uuid.uuid4())).id
    expired = (await _register(tenant, root, entry_id=entry)).id
    deleted = (await _register(tenant, root, entry_id=entry)).id
    await _expire_upload(other)  # 同一件同时越权且过期，先判归属。
    await _expire_upload(expired)
    await _soft_delete_upload(deleted)
    foreign = replace(tenant, tenant_id=f"test-{uuid.uuid4()}")
    missing = uuid.uuid4()
    stranger = replace(tenant, platform_user_id=uuid.uuid4())
    loaded: list[uuid.UUID] = []

    def record(row: ChannelUpload, _context: object) -> None:
        loaded.append(row.id)

    for actor, channel, ids, code, found in (
        (foreign, entry, [valid], ErrorCode.COMMON_NOT_FOUND, 0),
        (stranger, entry, [valid], ErrorCode.FORBIDDEN, 1),
        (tenant, uuid.uuid4(), [valid], ErrorCode.FORBIDDEN, 1),
        (tenant, entry, [other, missing, expired], ErrorCode.FORBIDDEN, 1),
        (tenant, entry, [missing, expired, other], ErrorCode.COMMON_NOT_FOUND, 0),
        (tenant, entry, [expired, other, missing], ErrorCode.UPLOAD_EXPIRED, 1),
        (tenant, entry, [valid, other, expired, missing], ErrorCode.FORBIDDEN, 2),
        (tenant, entry, [valid, deleted, other, expired], ErrorCode.COMMON_NOT_FOUND, 1),
        (tenant, entry, [valid, expired, missing, other], ErrorCode.UPLOAD_EXPIRED, 2),
    ):
        loaded.clear()
        sa.event.listen(ChannelUpload, "load", record)
        try:
            error = await _rejects(_resolve(actor, entry_id=channel, upload_ids=ids))
        finally:
            sa.event.remove(ChannelUpload, "load", record)
        assert error.code == code
        assert loaded == ids[:found], "不得读取首错之后的上传记录"


async def test_upload_admission_preserves_request_order_with_bounded_reads(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    limits = replace(DEFAULT_LIMITS, upload_max_per_message=20)
    ids = [(await _register(tenant, root, entry_id=entry)).id for _ in range(20)]
    for count in (0, 1, 2, 5, limits.upload_max_per_message):
        requested = ids[:count][::-1]
        with capture_sql(get_engine()) as reads:
            rows = await _resolve(tenant, entry_id=entry, upload_ids=requested, limits=limits)
        assert [row.id for row in rows] == requested
        assert len(reads) == int(bool(count))
        assert sum(sql.count("statement_timestamp()") for sql in reads) == int(bool(count))


async def test_admission_rejects_expired_count_and_empty_content(
    staging_tenant: tuple[TenantContext, Path],
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    limits = replace(DEFAULT_LIMITS, upload_max_per_message=2)

    # 空正文且无附件：显式校验失败；纯附件（无正文）放行
    error = await _rejects(
        _resolve(tenant, entry_id=entry, upload_ids=[], text="   ", limits=limits)
    )
    assert error.code == ErrorCode.COMMON_VALIDATION_ERROR

    # 数量边界：恰好等于上限放行，超一个显式拒绝
    uploads = [
        await _register(tenant, root, entry_id=entry) for _ in range(3)
    ]
    accepted = await _resolve(
        tenant, entry_id=entry, upload_ids=[u.id for u in uploads[:2]], text="", limits=limits
    )
    assert [row.id for row in accepted] == [u.id for u in uploads[:2]], "纯附件消息放行"
    error = await _rejects(
        _resolve(tenant, entry_id=entry, upload_ids=[u.id for u in uploads], limits=limits)
    )
    assert error.code == ErrorCode.ATTACHMENT_COUNT_EXCEEDED
    # 文案模板带 {limit}：必须回传单条消息附件上限，否则用户看到未渲染的占位符
    assert error.message_args == {"limit": limits.upload_max_per_message}

    # 重复 upload_id 即使同时超限也应优先拒绝，门禁失败不做数据库读取。
    for count in (2, 3):
        with capture_sql(get_engine()) as reads:
            error = await _rejects(
                _resolve(tenant, entry_id=entry, upload_ids=[uploads[0].id] * count, limits=limits)
            )
        assert error.code == ErrorCode.COMMON_VALIDATION_ERROR
        assert not reads

    # 过期只阻止新受理
    await _expire_upload(uploads[0].id)
    error = await _rejects(_resolve(tenant, entry_id=entry, upload_ids=[uploads[0].id], limits=limits))
    assert error.code == ErrorCode.UPLOAD_EXPIRED
    fresh = await _resolve(tenant, entry_id=entry, upload_ids=[uploads[1].id], limits=limits)
    assert fresh[0].id == uploads[1].id


# --------------------------------------------------------------------------------------
# B-253：受理创建 Run 自己的不可变 storage_key（真实 RunService）
# --------------------------------------------------------------------------------------


async def test_run_admission_publishes_its_own_immutable_artifact(
    staging_tenant: tuple[TenantContext, Path],
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
    execution_supervisor_boundary: ExecutionSupervisor,
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    conversation_id = await _seed_conversation(tenant, entry_id=entry)
    upload = await _register(tenant, root, entry_id=entry)

    started = await _start_run(
        tenant,
        fake_resolve,
        executor_factory,
        execution_supervisor_boundary,
        _request(tenant, conversation_id=conversation_id, entry_id=entry, upload_ids=[upload.id]),
        root=root,
    )
    await _drain(started)

    rows = await _artifact_rows(tenant.tenant_id)
    assert len(rows) == 1
    artifact = rows[0]
    run_key = run_artifact_storage_key(run_id=started.run_id, upload_id=upload.id)
    assert artifact.run_id == started.run_id
    assert artifact.storage_key == run_key, "受理创建 Run 自己的 storage_key，而不是复用暂存键"
    assert artifact.storage_key != upload.storage_key
    assert artifact.checksum == DOC_CHECKSUM
    assert artifact.artifact_type == "INBOUND_DOCUMENT"
    assert artifact.media_type == "application/pdf"
    assert artifact.size == len(DOC_BYTES)
    assert artifact.metadata_json["upload_id"] == str(upload.id)
    assert artifact.metadata_json["filename"] == "报告.pdf"
    assert artifact.metadata_json["source"] == "WEBCHAT"

    # 内容与校验和不可变：Run 键的字节 == 暂存原始字节；同键二次写入被拒（FileExistsError）
    run_path = root / run_key
    assert run_path.read_bytes() == DOC_BYTES
    assert "sha256:" + hashlib.sha256(run_path.read_bytes()).hexdigest() == artifact.checksum
    with pytest.raises(FileExistsError):
        NfsArtifactStore(root).write(run_key, b"tampered")

    # 登记行在受理后不被改写（上传引用不可变）
    reloaded = await _upload_row(upload.id)
    assert await _snapshot(reloaded) == await _snapshot(upload)

    await _assert_attachment_event(tenant.tenant_id, started.run_id, artifact.id)


async def _assert_attachment_event(tenant_id: str, run_id: uuid.UUID, artifact_id: uuid.UUID) -> None:
    # 事件载荷只带安全摘要（含 artifact_id），不带存储键
    async with get_session_factory()() as session:
        payload = await session.scalar(
            sa.text(
                "SELECT payload_json FROM runtime.canonical_event"
                " WHERE tenant_id = :tenant_id AND run_id = :run_id AND event_type = 'USER_MESSAGE'"
            ),
            {"tenant_id": tenant_id, "run_id": run_id},
        )
    assert payload is not None
    attachments = payload["attachments"]
    assert [item["artifact_id"] for item in attachments] == [str(artifact_id)]
    assert all("storage_key" not in item for item in attachments)


async def test_two_runs_get_independent_immutable_copies_of_the_same_upload(
    staging_tenant: tuple[TenantContext, Path],
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
    execution_supervisor_boundary: ExecutionSupervisor,
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    conversation_id = await _seed_conversation(tenant, entry_id=entry)
    upload = await _register(tenant, root, entry_id=entry)

    first = await _start_run(
        tenant,
        fake_resolve,
        executor_factory,
        execution_supervisor_boundary,
        _request(tenant, conversation_id=conversation_id, entry_id=entry, upload_ids=[upload.id]),
        root=root,
    )
    await _drain(first)
    second = await _start_run(
        tenant,
        fake_resolve,
        executor_factory,
        execution_supervisor_boundary,
        _request(tenant, conversation_id=conversation_id, entry_id=entry, upload_ids=[upload.id]),
        root=root,
    )
    await _drain(second)

    rows = await _artifact_rows(tenant.tenant_id)
    assert len(rows) == 2
    keys = {row.storage_key for row in rows}
    assert len(keys) == 2, "同一上传被多个 Run 引用时各自独立"
    first_key = run_artifact_storage_key(run_id=first.run_id, upload_id=upload.id)
    second_key = run_artifact_storage_key(run_id=second.run_id, upload_id=upload.id)
    assert keys == {first_key, second_key}
    assert {row.checksum for row in rows} == {DOC_CHECKSUM}
    assert (root / first_key).read_bytes() == DOC_BYTES
    assert (root / second_key).read_bytes() == DOC_BYTES

    # 某一 Run 的制品被清理不删其他 Run 的字节
    (root / first_key).unlink()
    assert not (root / first_key).exists()
    assert (root / second_key).read_bytes() == DOC_BYTES


async def test_staging_cleanup_never_deletes_accepted_run_artifacts(
    staging_tenant: tuple[TenantContext, Path],
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
    execution_supervisor_boundary: ExecutionSupervisor,
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    conversation_id = await _seed_conversation(tenant, entry_id=entry)
    accepted = await _register(tenant, root, entry_id=entry)
    unclaimed = await _register(
        tenant, root, entry_id=entry, storage_key=f"webchat/staging/{uuid.uuid4().hex}"
    )
    started = await _start_run(
        tenant,
        fake_resolve,
        executor_factory,
        execution_supervisor_boundary,
        _request(
            tenant, conversation_id=conversation_id, entry_id=entry, upload_ids=[accepted.id]
        ),
        root=root,
    )
    await _drain(started)
    run_key = run_artifact_storage_key(run_id=started.run_id, upload_id=accepted.id)

    # 两个暂存行都过期：已受理引用的与未归属的
    await _expire_upload(accepted.id)
    await _expire_upload(unclaimed.id)
    async with get_session_factory()() as session:
        removed = await cleanup_expired_staging(session, artifact_root=root)
        await session.commit()
    assert removed == 2

    # 暂存行软删、暂存文件删除；已受理 Run 制品字节完好
    assert (await _upload_row(accepted.id)).is_deleted is True
    assert (await _upload_row(unclaimed.id)).is_deleted is True
    assert not (root / accepted.storage_key).exists()
    assert not (root / unclaimed.storage_key).exists()
    assert (root / run_key).read_bytes() == DOC_BYTES, "暂存清理不能删除已受理制品"
    async with get_session_factory()() as session:
        again = await cleanup_expired_staging(session, artifact_root=root)
        await session.commit()
    assert again == 0, "清理幂等：已软删的行不再被重复计数"


async def test_replay_after_staging_expiry_returns_the_original_run(
    staging_tenant: tuple[TenantContext, Path],
    fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory,
    execution_supervisor_boundary: ExecutionSupervisor,
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    conversation_id = await _seed_conversation(tenant, entry_id=entry)
    upload = await _register(tenant, root, entry_id=entry)

    async def start(message_id: str, key: str) -> RunStart:
        request = _request(
            tenant, conversation_id=conversation_id, entry_id=entry,
            upload_ids=[upload.id], message_id=message_id,
        )
        return await _start_run(
            tenant, fake_resolve, executor_factory, execution_supervisor_boundary, request, root=root, key=key,
        )

    first = await start("original", "idem-b253-replay")
    await _drain(first)
    await _expire_upload(upload.id)
    (root / upload.storage_key).unlink()
    with capture_sql(get_engine()) as reads:
        replay = await start("original", "idem-b253-replay")
        await _drain(replay)
    assert not any("runtime.channel_upload" in sql for sql in reads)
    assert replay.run_id == first.run_id
    assert await _run_count(tenant.tenant_id) == 1
    assert len(await _artifact_rows(tenant.tenant_id)) == 1

    error = await _rejects(start("new", "idem-b253-new"))
    assert error.code == ErrorCode.UPLOAD_EXPIRED
    assert await _run_count(tenant.tenant_id) == 1
    assert len(await _artifact_rows(tenant.tenant_id)) == 1


@pytest.mark.parametrize("retention", [False, True])
@pytest.mark.parametrize("before_read", [False, True])
async def test_cleanup_before_read_or_before_publication(
    staging_tenant: tuple[TenantContext, Path], fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory, execution_supervisor_boundary: ExecutionSupervisor,
    monkeypatch: pytest.MonkeyPatch, retention: bool, before_read: bool,
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    conversation = await _seed_conversation(tenant, entry_id=entry)
    first, last = [await _register(tenant, root, entry_id=entry) for _ in range(2)]
    request = _request(tenant, conversation_id=conversation, entry_id=entry, upload_ids=[first.id, last.id])
    original = RunService._resolve_message_uploads

    async def sweep() -> None:
        await _expire_upload(last.id)
        async with get_session_factory().begin() as session:
            if retention:
                report = await cleanup_staging_uploads(
                    session, artifact_root=root, tenant_id=tenant.tenant_id, grace_seconds=0,
                )
                assert report.removed == 1
            else:
                assert await cleanup_expired_staging(session, artifact_root=root) == 1

    async def resolve(
        service: RunService, message: RunRequest, tenant_id: str, webchat: WebchatSettings,
    ) -> tuple[ChannelUpload, ...]:
        rows = await original(service, message, tenant_id, webchat)
        await sweep()
        return rows

    if before_read:
        await sweep()
    else:
        monkeypatch.setattr(RunService, "_resolve_message_uploads", resolve)
    error = await _rejects(_start_run(
        tenant, fake_resolve, executor_factory, execution_supervisor_boundary, request, root=root,
    ))
    assert error.code == (ErrorCode.COMMON_NOT_FOUND if before_read else ErrorCode.UPLOAD_EXPIRED)
    assert (await _upload_row(last.id)).is_deleted and not (root / last.storage_key).exists()
    assert (root / first.storage_key).read_bytes() == DOC_BYTES
    assert await _run_count(tenant.tenant_id) == 0
    assert await _artifact_rows(tenant.tenant_id) == []
    assert not any(path.is_file() for path in (root / "runs").rglob("*"))


@pytest.mark.parametrize("fault, code", [
    ("missing", ErrorCode.UPLOAD_EXPIRED),
    ("tampered", ErrorCode.COMMON_CONFLICT),
    ("link", ErrorCode.COMMON_INTERNAL_ERROR),
])
async def test_publication_failure_has_no_side_effects(
    staging_tenant: tuple[TenantContext, Path], fake_resolve: FakeResolveClient,
    executor_factory: ExecutorFactory, execution_supervisor_boundary: ExecutionSupervisor,
    monkeypatch: pytest.MonkeyPatch, fault: str, code: ErrorCode,
) -> None:
    tenant, root = staging_tenant
    entry = uuid.uuid4()
    conversation = await _seed_conversation(tenant, entry_id=entry)
    upload = await _register(tenant, root, entry_id=entry)
    request = _request(tenant, conversation_id=conversation, entry_id=entry, upload_ids=[upload.id])
    path = root / upload.storage_key
    if fault == "missing":
        path.unlink()
    elif fault == "tampered":
        path.write_bytes(b"different bytes than registered")
    else:
        monkeypatch.setattr(os, "link", Mock(side_effect=OSError))
    error = await _rejects(_start_run(
        tenant, fake_resolve, executor_factory, execution_supervisor_boundary, request, root=root,
    ))
    assert error.code == code
    assert await _run_count(tenant.tenant_id) == 0
    assert await _artifact_rows(tenant.tenant_id) == []
    if fault == "link":
        assert path.read_bytes() == DOC_BYTES
        assert not any(p.is_file() for p in (root / "runs").rglob("*"))
    else:
        assert not any((root / "runs").rglob("*"))
