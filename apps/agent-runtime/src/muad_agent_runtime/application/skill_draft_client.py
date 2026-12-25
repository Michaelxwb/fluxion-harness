"""Runtime → Console 草稿内部 API 客户端（API-03 / API-10 取件与回写）。

- 取件：``GET /internal/skills/drafts/{draft_id}/archive``，二进制 zip + ``X-Draft-Revision``；
- 回写：``POST /internal/skills/drafts/{draft_id}/apply``，一次批量 + revision CAS；
- 只携带受信 Run 上下文里的 tenant/owner，模型参数不能覆盖；
- 不记录草稿内容/Cookie/Token；错误码原样透传（DRAFT_REVISION_CONFLICT 等）。
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx
from muad_agent_core.skill.draft_shell import (
    DraftShellApplyResult,
    DraftShellArchive,
    DraftShellChange,
    DraftShellError,
    DraftShellRequest,
)
from muad_agent_tools.ports import DraftArchive
from muad_logging import get_logger

INTERNAL_SERVICE_HEADER = "X-Internal-Service"
REVISION_HEADER = "X-Draft-Revision"
DEFAULT_TIMEOUT_SEC = 30.0
logger = get_logger(__name__)


class ConsoleDraftShellClient:
    """草稿 Shell 的 Console 适配器；可注入 ASGI 客户端用于验收。"""

    def __init__(
        self,
        base_url: str,
        *,
        service_token: str | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("draft shell client timeout_sec must be positive")
        self._base_url = base_url.rstrip("/")
        self._service_token = service_token
        self._timeout_sec = timeout_sec
        self._client = client
        self._owns_client = client is None

    async def fetch_archive(self, request: DraftShellRequest) -> DraftShellArchive:
        path = f"/internal/skills/drafts/{request.draft_id}/archive"
        response = await self._request(
            "GET",
            path,
            params={
                "tenant_id": request.tenant_id,
                "owner_user_id": request.owner_user_id,
                "agent_id": request.agent_id,
            },
            accept="application/zip",
        )
        if response.status_code >= 400:
            raise _response_error(response)
        return _archive_from_response(request, response)

    async def acquire_test_occupancy(
        self,
        request: DraftShellRequest,
        *,
        deadline_at: datetime,
        owner_token: str,
    ) -> DraftShellArchive:
        response = await self._request(
            "POST",
            f"/internal/skills/drafts/{request.draft_id}/test-occupancy",
            json={
                "tenant_id": request.tenant_id,
                "owner_user_id": request.owner_user_id,
                "agent_id": request.agent_id,
                "owner_token": owner_token,
                "execution_id": str(_execution_uuid(request.execution_id)),
                "run_id": _optional_uuid(request.run_id),
                "deadline_at": deadline_at.isoformat(),
            },
            accept="application/zip",
        )
        if response.status_code >= 400:
            raise _response_error(response)
        return _archive_from_response(request, response)

    async def release_test_occupancy(
        self, request: DraftShellRequest, *, owner_token: str
    ) -> None:
        response = await self._request(
            "POST",
            f"/internal/skills/drafts/{request.draft_id}/test-occupancy/release",
            json={
                "tenant_id": request.tenant_id,
                "owner_user_id": request.owner_user_id,
                "agent_id": request.agent_id,
                "owner_token": owner_token,
            },
        )
        if response.status_code >= 400:
            raise _response_error(response)

    async def apply_changes(
        self,
        request: DraftShellRequest,
        *,
        expected_revision: int,
        changes: Sequence[DraftShellChange],
        deletions: Sequence[str],
        owner_token: str | None = None,
    ) -> DraftShellApplyResult:
        body: dict[str, Any] = {
            "tenant_id": request.tenant_id,
            "owner_user_id": request.owner_user_id,
            "agent_id": request.agent_id,
            "expected_revision": expected_revision,
            "changes": [_encoded_change(change) for change in changes],
            "deletions": list(deletions),
        }
        if owner_token is not None:
            body["owner_token"] = owner_token
        response = await self._request(
            "POST",
            f"/internal/skills/drafts/{request.draft_id}/apply",
            json=body,
        )
        if response.status_code >= 400:
            raise _response_error(response)
        payload = _payload(response)
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("revision"), int):
            logger.warning("draft_shell_apply_envelope_invalid draft_id=%s", request.draft_id)
            raise DraftShellError("COMMON_INTERNAL_ERROR", "draft apply response is invalid")
        changed = data.get("changed_files")
        return DraftShellApplyResult(
            revision=int(data["revision"]),
            changed_files=tuple(str(item) for item in changed) if isinstance(changed, list) else (),
        )

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        accept: str = "application/json",
    ) -> httpx.Response:
        headers = {"Accept": accept}
        if self._service_token:
            headers[INTERNAL_SERVICE_HEADER] = self._service_token
        url = f"{self._base_url}{path}"
        try:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=self._timeout_sec, trust_env=False)
            return await self._client.request(
                method, url, params=params, json=json, headers=headers
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "draft_shell_console_unavailable method=%s path=%s error=%s",
                method,
                path,
                type(exc).__name__,
            )
            raise DraftShellError(
                "COMMON_INTERNAL_ERROR", "console draft API is unavailable"
            ) from exc



def _archive_from_response(request: DraftShellRequest, response: httpx.Response) -> DraftShellArchive:
    revision = response.headers.get(REVISION_HEADER, "")
    if not revision.isdigit():
        logger.warning("draft_shell_archive_missing_revision draft_id=%s", request.draft_id)
        raise DraftShellError("COMMON_INTERNAL_ERROR", "draft archive revision is missing")
    try:
        agent_id = str(uuid.UUID(response.headers.get("X-Draft-Agent-Id", "")))
    except ValueError as exc:
        logger.warning("draft_shell_archive_invalid_agent draft_id=%s", request.draft_id)
        raise DraftShellError("COMMON_INTERNAL_ERROR", "draft archive agent is invalid") from exc
    return DraftShellArchive(
        draft_id=str(uuid.UUID(request.draft_id)),
        revision=int(revision),
        zip_bytes=response.content,
        agent_id=agent_id,
    )


def _execution_uuid(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError):
        return uuid.uuid5(uuid.NAMESPACE_URL, f"muad:draft-test-execution:{raw}")


def _optional_uuid(raw: str) -> str | None:
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError):
        return None


def _encoded_change(change: DraftShellChange) -> dict[str, str]:
    try:
        return {"path": change.path, "content": change.content.decode("utf-8")}
    except UnicodeDecodeError:
        return {
            "path": change.path,
            "content_base64": base64.b64encode(change.content).decode("ascii"),
        }


def _payload(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise DraftShellError("COMMON_INTERNAL_ERROR", "console returned an invalid envelope") from exc
    if not isinstance(payload, dict):
        raise DraftShellError("COMMON_INTERNAL_ERROR", "console returned an invalid envelope")
    return payload


def _response_error(response: httpx.Response) -> DraftShellError:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    code = payload.get("code") if isinstance(payload, dict) else None
    message = payload.get("msg") if isinstance(payload, dict) else None
    data = payload.get("data") if isinstance(payload, dict) else None
    error_code = code if isinstance(code, str) and code else "COMMON_INTERNAL_ERROR"
    return DraftShellError(
        error_code,
        message if isinstance(message, str) and message else f"console returned HTTP {response.status_code}",
        data=data if isinstance(data, dict) else None,
        retryable=True if error_code == "DRAFT_TEST_BUSY" else None,
    )


class ConsoleSkillDraftClient:
    """草稿 CRUD / 校验 / 提交的 Console 内部客户端（API-03 / API-04 / API-12）。

    身份（tenant_id / owner_user_id）由 Runtime 工具从受信 Run 上下文注入，模型参数不可覆盖。
    """

    def __init__(
        self,
        base_url: str,
        *,
        service_token: str | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("draft client timeout_sec must be positive")
        self._base_url = base_url.rstrip("/")
        self._service_token = service_token
        self._timeout_sec = timeout_sec
        self._client = client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def create(
        self, *, tenant_id: str, owner_user_id: str, agent_id: str, key: str
    ) -> dict[str, Any]:
        return await self._call(
            "POST",
            "/internal/skills/drafts",
            json={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
                "key": key,
            },
        )

    async def metadata(
        self, draft_id: str, *, tenant_id: str, owner_user_id: str, agent_id: str
    ) -> dict[str, Any]:
        return await self._call(
            "GET",
            f"/internal/skills/drafts/{draft_id}",
            params={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
            },
        )

    async def read(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        agent_id: str,
        path: str,
    ) -> dict[str, Any]:
        return await self._call(
            "GET",
            f"/internal/skills/drafts/{draft_id}/files",
            params={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
                "path": path,
            },
        )

    async def write(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        agent_id: str,
        path: str,
        content: str,
        expected_revision: int,
    ) -> dict[str, Any]:
        return await self._call(
            "PUT",
            f"/internal/skills/drafts/{draft_id}/files",
            json={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
                "path": path,
                "content": content,
                "expected_revision": expected_revision,
            },
        )

    async def apply(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        agent_id: str,
        expected_revision: int,
        changes: Sequence[DraftShellChange],
    ) -> dict[str, Any]:
        """一次批量写入 + revision CAS：草稿导入走这里（二进制成员由 `_encoded_change` 转 base64）。"""
        return await self._call(
            "POST",
            f"/internal/skills/drafts/{draft_id}/apply",
            json={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
                "expected_revision": expected_revision,
                "changes": [_encoded_change(change) for change in changes],
                "deletions": [],
            },
        )

    async def delete_file(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        agent_id: str,
        path: str,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "owner_user_id": owner_user_id,
            "agent_id": agent_id,
            "path": path,
        }
        if expected_revision is not None:
            params["expected_revision"] = expected_revision
        return await self._call(
            "DELETE", f"/internal/skills/drafts/{draft_id}/files", params=params
        )

    async def delete(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        agent_id: str,
        expected_revision: int,
    ) -> dict[str, Any]:
        return await self._call(
            "DELETE",
            f"/internal/skills/drafts/{draft_id}",
            params={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
                "expected_revision": expected_revision,
            },
        )

    async def review(
        self, draft_id: str, *, tenant_id: str, owner_user_id: str, agent_id: str
    ) -> dict[str, Any]:
        return await self._call(
            "POST",
            f"/internal/skills/drafts/{draft_id}/review",
            json={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
            },
        )

    async def status(
        self, draft_id: str, *, tenant_id: str, owner_user_id: str, agent_id: str
    ) -> dict[str, Any]:
        return await self._call(
            "GET",
            f"/internal/skills/drafts/{draft_id}/status",
            params={
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "agent_id": agent_id,
            },
        )

    async def submit(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        agent_id: str,
        expected_revision: int,
        version: str | None,
        default_script: str | None,
        submitted_agent_id: str | None,
        submitted_channel: str | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "tenant_id": tenant_id,
            "owner_user_id": owner_user_id,
            "agent_id": agent_id,
            "expected_revision": expected_revision,
        }
        if version is not None:
            body["version"] = version
        if default_script is not None:
            body["default_script"] = default_script
        if submitted_agent_id is not None:
            body["submitted_agent_id"] = submitted_agent_id
        if submitted_channel is not None:
            body["submitted_channel"] = submitted_channel
        return await self._call(
            "POST", f"/internal/skills/drafts/{draft_id}/submit", json=body
        )

    async def export_archive(
        self, *, draft_id: str | None, key: str | None, tenant_id: str,
        owner_user_id: str, agent_id: str, if_none_match: str | None,
    ) -> DraftArchive:
        try:
            if draft_id is not None:
                draft_id = str(uuid.UUID(draft_id))
        except ValueError as exc:
            raise DraftShellError("COMMON_VALIDATION_ERROR", "draft_id must be a UUID") from exc
        suffix = f"{draft_id}/archive" if draft_id else f"by-key/{quote(key or '', safe='')}/review-archive"
        response = await self._send(
            "GET",
            f"/internal/skills/drafts/{suffix}",
            params={"tenant_id": tenant_id, "owner_user_id": owner_user_id, "agent_id": agent_id},
            accept="application/zip",
            if_none_match=if_none_match,
        )
        try:
            archive_id = str(uuid.UUID(response.headers["X-Draft-Id"]))
            archive_key = response.headers["X-Draft-Key"]
            revision = int(response.headers[REVISION_HEADER])
            etag = response.headers["ETag"]
            if (
                response.status_code not in (200, 304)
                or response.headers["X-Draft-Agent-Id"] != agent_id
                or (draft_id is not None and draft_id != archive_id)
                or (key is not None and key != archive_key)
                or revision < 1
                or not archive_key
                or (response.status_code == 304 and etag != if_none_match)
            ):
                raise ValueError("invalid archive metadata")
        except (KeyError, ValueError) as exc:
            raise DraftShellError("COMMON_INTERNAL_ERROR", "draft archive identity is invalid") from exc
        return DraftArchive(
            content=response.content if response.status_code == 200 else None,
            revision=revision,
            draft_id=archive_id,
            key=archive_key,
            etag=etag,
        )

    async def _call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self._send(method, path, params=params, json=json)
        payload = _payload(response)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise DraftShellError("COMMON_INTERNAL_ERROR", "console draft response is invalid")
        return data

    async def _send(
        self, method: str, path: str, *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        accept: str = "application/json",
        if_none_match: str | None = None,
    ) -> httpx.Response:
        headers = {"Accept": accept}
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        if self._service_token:
            headers[INTERNAL_SERVICE_HEADER] = self._service_token
        url = f"{self._base_url}{path}"
        try:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=self._timeout_sec, trust_env=False)
            response = await self._client.request(
                method, url, params=params, json=json, headers=headers
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "skill_draft_console_unavailable method=%s path=%s error=%s",
                method,
                path,
                type(exc).__name__,
            )
            raise DraftShellError(
                "COMMON_INTERNAL_ERROR", "console draft API is unavailable"
            ) from exc
        if response.status_code >= 400:
            raise _response_error(response)
        return response


__all__ = ["ConsoleDraftShellClient", "ConsoleSkillDraftClient"]
