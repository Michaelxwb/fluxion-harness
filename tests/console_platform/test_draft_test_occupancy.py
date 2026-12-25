"""TASK-013: Console draft test occupancy (PG row short transaction, no advisory lock)."""

from __future__ import annotations

import asyncio
import shutil
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_console_platform.application.skill_draft_service import DraftChange, SkillDraftService
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.control import SkillDraft
from muad_console_platform.main import app

from tests.internal_service import TOKEN as INTERNAL_TOKEN

pytestmark = pytest.mark.integration
SKILL_MD = "---\nname: occupancy-test\ndescription: test\n---\n\nbody\n"


@pytest.fixture
async def draft_context() -> AsyncIterator[dict[str, object]]:
    tenant = f"occ-{uuid.uuid4().hex}"
    owner = uuid.uuid4()
    agent = uuid.uuid4()
    key = f"draft-{uuid.uuid4().hex[:8]}"
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            service = SkillDraftService(session)
            view = await service.create(tenant, owner, agent, key)
            draft_id = uuid.UUID(str(view["id"]))
            await service.write(
                tenant,
                owner,
                agent,
                draft_id,
                path="SKILL.md",
                content=SKILL_MD,
                expected_revision=1,
            )
    try:
        yield {
            "tenant": tenant,
            "owner": owner,
            "agent": agent,
            "key": key,
            "draft_id": draft_id,
        }
    finally:
        async with factory() as session:
            await session.execute(
                sa.text("DELETE FROM control.skill_draft WHERE tenant_id = :t"),
                {"t": tenant},
            )
            await session.execute(
                sa.text("DELETE FROM control.config_audit_log WHERE tenant_id = :t"),
                {"t": tenant},
            )
            await session.commit()
        root = Path(SharedSettings().workspace_root)
        target = root / tenant
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)


async def _acquire(
    ctx: dict[str, object],
    *,
    token: str = "owner-token",
    deadline: datetime | None = None,
) -> tuple[dict, bytes, str, datetime]:
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            return await SkillDraftService(session).acquire_test_occupancy(
                str(ctx["tenant"]),
                ctx["owner"],
                ctx["agent"],
                ctx["draft_id"],
                owner_token=token,
                execution_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                deadline_at=deadline or (datetime.now(UTC) + timedelta(seconds=60)),
            )


async def _draft_row(draft_id: uuid.UUID) -> SkillDraft:
    async with get_session_factory()() as session:
        row = await session.get(SkillDraft, draft_id)
        assert row is not None
        return row


async def test_acquire_busy_release_and_delete_archive_guard(
    draft_context: dict[str, object],
) -> None:
    ctx = draft_context
    deadline = datetime.now(UTC) + timedelta(seconds=60)
    view, archive, etag, expires = await _acquire(ctx, token="tok-a", deadline=deadline)
    assert view["id"] == str(ctx["draft_id"])
    assert archive and etag
    assert expires > deadline
    row = await _draft_row(ctx["draft_id"])  # type: ignore[arg-type]
    assert row.test_lease_owner_token == "tok-a"
    assert row.test_execution_id is not None and row.test_run_id is not None
    assert row.test_lease_until == expires

    with pytest.raises(AppError) as busy:
        await _acquire(ctx, token="tok-b")
    assert busy.value.code == ErrorCode.DRAFT_TEST_BUSY

    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            service = SkillDraftService(session)
            with pytest.raises(AppError) as archive_busy:
                await service.archive(
                    str(ctx["tenant"]), ctx["owner"], ctx["agent"], ctx["draft_id"]
                )
            assert archive_busy.value.code == ErrorCode.DRAFT_TEST_BUSY
            with pytest.raises(AppError) as delete_busy:
                await service.delete_draft(
                    str(ctx["tenant"]),
                    ctx["owner"],
                    ctx["agent"],
                    ctx["draft_id"],
                    expected_revision=2,
                )
            assert delete_busy.value.code == ErrorCode.DRAFT_TEST_BUSY

    async with factory() as session:
        async with session.begin():
            stale = await SkillDraftService(session).release_test_occupancy(
                str(ctx["tenant"]), ctx["owner"], ctx["agent"], ctx["draft_id"],
                owner_token="tok-wrong",
            )
            assert stale["released"] is False
    assert (await _draft_row(ctx["draft_id"])).test_lease_owner_token == "tok-a"  # type: ignore[arg-type]

    async with factory() as session:
        async with session.begin():
            released = await SkillDraftService(session).release_test_occupancy(
                str(ctx["tenant"]), ctx["owner"], ctx["agent"], ctx["draft_id"],
                owner_token="tok-a",
            )
            assert released["released"] is True
    row = await _draft_row(ctx["draft_id"])  # type: ignore[arg-type]
    assert row.test_lease_owner_token is None and row.test_lease_until is None

    async with factory() as session:
        async with session.begin():
            service = SkillDraftService(session)
            _, data, _ = await service.archive(
                str(ctx["tenant"]), ctx["owner"], ctx["agent"], ctx["draft_id"]
            )
            assert data
            deleted = await service.delete_draft(
                str(ctx["tenant"]),
                ctx["owner"],
                ctx["agent"],
                ctx["draft_id"],
                expected_revision=2,
            )
            assert deleted["deleted"] is True


async def test_expired_occupancy_can_be_reclaimed(
    draft_context: dict[str, object],
) -> None:
    ctx = draft_context
    await _acquire(ctx, token="expired-token")
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            await session.execute(
                sa.update(SkillDraft)
                .where(SkillDraft.id == ctx["draft_id"])
                .values(test_lease_until=sa.func.now() - sa.text("interval '1 second'"))
            )
    view, archive, _, expires = await _acquire(ctx, token="new-token")
    assert view["id"] == str(ctx["draft_id"]) and archive
    assert expires > datetime.now(UTC)
    row = await _draft_row(ctx["draft_id"])  # type: ignore[arg-type]
    assert row.test_lease_owner_token == "new-token"


async def test_concurrent_acquire_has_one_winner(draft_context: dict[str, object]) -> None:
    ctx = draft_context

    async def attempt(token: str) -> str:
        try:
            await _acquire(ctx, token=token)
            return "OK"
        except AppError as exc:
            return str(exc.code)

    results = await asyncio.gather(attempt("t1"), attempt("t2"))
    assert sorted(results) == ["DRAFT_TEST_BUSY", "OK"]


async def test_internal_occupancy_http_routes(draft_context: dict[str, object]) -> None:
    ctx = draft_context
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            draft = await SkillDraftService(session).create(
                str(ctx["tenant"]), ctx["owner"], ctx["agent"], f"http-{uuid.uuid4().hex[:6]}"
            )
            draft_id = draft["id"]
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Internal-Service": INTERNAL_TOKEN},
    ) as client:
        response = await client.post(
            f"/internal/skills/drafts/{draft_id}/test-occupancy",
            json={
                "tenant_id": ctx["tenant"],
                "owner_user_id": str(ctx["owner"]),
                "agent_id": str(ctx["agent"]),
                "owner_token": "http-token",
                "execution_id": str(uuid.uuid4()),
                "run_id": str(uuid.uuid4()),
                "deadline_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
            },
            headers={"Accept": "application/zip"},
        )
        assert response.status_code == 200, response.text
        assert response.headers["X-Draft-Test-Token"] == "http-token"
        released = await client.post(
            f"/internal/skills/drafts/{draft_id}/test-occupancy/release",
            json={
                "tenant_id": ctx["tenant"],
                "owner_user_id": str(ctx["owner"]),
                "agent_id": str(ctx["agent"]),
                "owner_token": "http-token",
            },
        )
        assert released.status_code == 200, released.text
        assert released.json()["data"]["released"] is True


async def test_stale_apply_owner_token_rejected_after_expiry_and_reacquire(
    draft_context: dict[str, object],
) -> None:
    ctx = draft_context
    _, _, _, _ = await _acquire(ctx, token="tok-old")
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            await session.execute(
                sa.update(SkillDraft)
                .where(SkillDraft.id == ctx["draft_id"])
                .values(test_lease_until=sa.func.clock_timestamp() - sa.text("interval '1 second'"))
            )
    await _acquire(ctx, token="tok-new")
    async with factory() as session:
        async with session.begin():
            service = SkillDraftService(session)
            with pytest.raises(AppError) as stale:
                await service.apply_changes(
                    str(ctx["tenant"]),
                    ctx["owner"],
                    ctx["agent"],
                    ctx["draft_id"],
                    expected_revision=2,
                    changes=[DraftChange(path="SKILL.md", content=b"stale write")],
                    deletions=[],
                    owner_token="tok-old",
                )
            assert stale.value.code == ErrorCode.DRAFT_TEST_BUSY
            with pytest.raises(AppError) as missing:
                await service.apply_changes(
                    str(ctx["tenant"]),
                    ctx["owner"],
                    ctx["agent"],
                    ctx["draft_id"],
                    expected_revision=2,
                    changes=[DraftChange(path="SKILL.md", content=b"no token")],
                    deletions=[],
                )
            assert missing.value.code == ErrorCode.DRAFT_TEST_BUSY
            applied = await service.apply_changes(
                str(ctx["tenant"]),
                ctx["owner"],
                ctx["agent"],
                ctx["draft_id"],
                expected_revision=2,
                changes=[DraftChange(path="SKILL.md", content=b"new write")],
                deletions=[],
                owner_token="tok-new",
            )
            assert applied["revision"] == 3
    row = await _draft_row(ctx["draft_id"])  # type: ignore[arg-type]
    assert row.revision == 3
