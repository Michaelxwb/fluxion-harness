"""草稿 Runtime 工具（skill_draft_*）：身份注入、契约透传与错误映射。"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from muad_agent_core.skill.draft_shell import DraftShellChange, DraftShellError
from muad_agent_core.tools import ToolCall, ToolError
from muad_agent_runtime.application.draft_tools import SkillDraftTools
from muad_agent_runtime.application.skill_draft_client import ConsoleSkillDraftClient
from muad_agent_tools.ports import PackageArchive
from muad_agent_tools.runtime.drafts import draft_definition
from muad_skill_sdk.skill_resources import MAX_RESOURCE_PAGE_LINES


@dataclass(frozen=True)
class _Context:
    tenant_id: str = "tenant-a"
    owner_user_id: str = "4f2b6f2e-6c0a-4a3d-9f35-3f0f2f9cbe11"
    agent_id: str = "d0f0d0e0-1b1b-4c4c-8d8d-2a2a2a2a2a2a"
    run_id: str = "run-1"


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args, kwargs))
        # Console 的 draft_view 用 `id`；工具层再补 `draft_id` 别名
        return {"ok": True, "call": name, "id": "draft-1", "revision": 4}

    async def create(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("create", args, kwargs)

    async def metadata(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("metadata", args, kwargs)

    async def read(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("read", args, kwargs)

    async def write(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("write", args, kwargs)

    async def delete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("delete", args, kwargs)

    async def delete_file(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("delete_file", args, kwargs)

    async def review(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("review", args, kwargs)

    async def status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("status", args, kwargs)

    async def submit(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._record("submit", args, kwargs)

    async def apply(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("apply", args, kwargs))
        changes = kwargs.get("changes", ())
        return {
            "revision": 5,
            "file_count": len(changes),
            "total_size": sum(len(change.content) for change in changes),
            "changed_files": [change.path for change in changes],
        }


def _tools(client: Any) -> SkillDraftTools:
    return SkillDraftTools(client, _Context())


def test_definitions_expose_one_action_tool() -> None:
    tools = _tools(_FakeClient())
    definition = draft_definition(tools.dispatch, max_page_lines=MAX_RESOURCE_PAGE_LINES)
    assert definition.name == "skill_draft"
    assert definition.handler == tools.dispatch
    assert definition.write_targets is not None
    assert definition.write_targets({"draft_id": "d", "key": "k"}) == {"draft:d"}
    schema = definition.input_schema
    assert schema["required"] == ["action"]
    assert set(schema["properties"]["action"]["enum"]) == {
        "create",
        "get",
        "read",
        "write",
        "delete",
        "review",
        "status",
        "submit",
        "import",
    }
    assert "artifact_id" in schema["properties"]
    assert "skill_key" in schema["properties"]
    assert schema["properties"]["offset_line"] == {"type": "integer", "minimum": 0}
    assert schema["properties"]["limit_lines"]["maximum"] == 2000
    assert schema["additionalProperties"] is False


async def _payload(coro):
    """Parse action output, including typed ToolError bodies raised by the action."""
    try:
        value = await coro
    except ToolError as exc:
        return json.loads(exc.content())
    return json.loads(value)


async def test_dispatch_routes_actions_to_the_console_client() -> None:
    client = _FakeClient()
    tools = _tools(client)
    await tools.dispatch(
        {"action": "create", "key": "my-skill"},
        call=ToolCall(call_id="c1", name="skill_draft"),
    )
    await tools.dispatch(
        {"action": "read", "draft_id": "draft-1", "path": "SKILL.md"},
        call=ToolCall(call_id="c2", name="skill_draft"),
    )
    assert [call[0] for call in client.calls] == ["create", "read"]


async def test_create_uses_run_identity_and_ignores_model_identity() -> None:
    client = _FakeClient()
    tools = _tools(client)
    payload = json.loads(
        await tools.create(
            {"key": "my-skill", "tenant_id": "other", "owner_user_id": "other"},
            call_id="c1",
        )
    )
    assert payload["call"] == "create"
    _, args, kwargs = client.calls[0]
    assert args == ()
    assert kwargs == {
        "tenant_id": "tenant-a",
        "owner_user_id": _Context().owner_user_id,
        "agent_id": _Context().agent_id,
        "key": "my-skill",
    }


async def test_write_forwards_revision_cas() -> None:
    client = _FakeClient()
    tools = _tools(client)
    await tools.write(
        {
            "draft_id": "draft-1",
            "path": "scripts/run.py",
            "content": "print('x')\n",
            "expected_revision": 7,
        },
        call_id="c1",
    )
    _, args, kwargs = client.calls[0]
    assert args == ("draft-1",)
    assert kwargs["path"] == "scripts/run.py"
    assert kwargs["expected_revision"] == 7
    assert kwargs["tenant_id"] == "tenant-a"


async def test_key_addresses_the_draft_without_a_uuid() -> None:
    """模型只给 key（skill 名）时：先幂等解析 draft_id，再执行目标动作。"""
    client = _FakeClient()
    tools = _tools(client)
    payload = json.loads(
        await tools.status({"action": "status", "key": "weather-query"}, call_id="c1")
    )
    assert [call[0] for call in client.calls] == ["create", "status"]
    _, args, kwargs = client.calls[1]
    assert args == ("draft-1",)
    assert kwargs["tenant_id"] == "tenant-a"
    assert payload["call"] == "status"


async def test_key_resolution_supplies_the_current_revision_for_write_and_submit() -> None:
    """按 key 写入/提交时，revision 默认取解析到的当前值，模型不必先猜数字。"""
    client = _FakeClient()
    tools = _tools(client)
    await tools.write(
        {"key": "weather-query", "path": "SKILL.md", "content": "x"}, call_id="c1"
    )
    await tools.submit({"key": "weather-query", "version": "1.0.3"}, call_id="c2")
    write = client.calls[1]
    submit = client.calls[3]
    assert write[1] == ("draft-1",) and write[2]["expected_revision"] == 4
    assert submit[1] == ("draft-1",) and submit[2]["expected_revision"] == 4


async def test_create_and_get_expose_the_draft_id_alias() -> None:
    """Console 返回 `id`；工具输出同时给 `draft_id`，模型不用猜键名。"""
    client = _FakeClient()
    tools = _tools(client)
    created = json.loads(await tools.create({"key": "weather-query"}, call_id="c1"))
    fetched = json.loads(await tools.get({"key": "weather-query"}, call_id="c2"))
    assert created["draft_id"] == "draft-1" and created["id"] == "draft-1"
    assert fetched["draft_id"] == "draft-1"


async def test_missing_draft_id_and_key_names_both_options() -> None:
    payload = await _payload(
        _tools(_FakeClient()).status({"action": "status"}, call_id="c1")
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "draft_id" in payload["error"]["message"] and "key" in payload["error"]["message"]


def test_description_states_path_base_and_submit_keeps_the_draft() -> None:
    description = draft_definition(
        _tools(_FakeClient()).dispatch, max_page_lines=MAX_RESOURCE_PAGE_LINES,
    ).description
    assert "relative to the draft root" in description
    assert 'path=""' in description
    assert "does not release or delete" in description
    assert "skill_key" in description
    assert "read_skill_resource" in description
    assert "write(draft_id|key, path, content, expected_revision)" in description
    assert "delete(draft_id|key, expected_revision[, path])" in description
    assert "import(draft_id|key, artifact_id|skill_key, expected_revision)" in description
    assert (
        "submit(draft_id|key, expected_revision[, version, default_script])" in description
    )
    assert "required when addressing a draft by draft_id" in description
    assert "only when the draft is addressed by key" in description
    schema = draft_definition(
        _tools(_FakeClient()).dispatch, max_page_lines=MAX_RESOURCE_PAGE_LINES,
    ).input_schema
    assert "required for write/delete/import/submit with draft_id".lower() in schema[
        "properties"
    ]["expected_revision"]["description"].lower()
    creator = (
        __import__("pathlib").Path(__file__).resolve().parents[2]
        / "skills/self-skill-creator/SKILL.md"
    ).read_text(encoding="utf-8")
    assert "delete" in creator and "draft_id` 寻址必须带当前 `expected_revision`" in creator
    assert "write/delete/import/submit" in creator


async def test_description_revision_contract_matches_all_state_changing_actions() -> None:
    client = _FakeClient()
    packages = _FakePackages(_zip_bytes([("SKILL.md", b"x")]))
    tools = SkillDraftTools(client, _Context(), packages=packages)
    calls = {
        "write": lambda: tools.write(
            {"draft_id": "draft-1", "path": "SKILL.md", "content": "x"}, call_id="c1"
        ),
        "delete": lambda: tools.delete({"draft_id": "draft-1", "path": "SKILL.md"}, call_id="c1"),
        "import": lambda: tools.import_package(
            {"draft_id": "draft-1", "artifact_id": "artifact-1"}, call_id="c1"
        ),
        "submit": lambda: tools.submit({"draft_id": "draft-1"}, call_id="c1"),
    }
    for action, call in calls.items():
        payload = await _payload(call())
        assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
        assert f"{action}: missing expected_revision" in payload["error"]["message"]
    assert not [entry for entry in client.calls if entry[0] in {"write", "delete", "submit", "apply"}]


async def test_read_defaults_to_the_draft_root_listing() -> None:
    client = _FakeClient()
    await _tools(client).read({"draft_id": "draft-1"}, call_id="c1")
    _, _, kwargs = client.calls[0]
    assert kwargs["path"] == ""
    assert kwargs["agent_id"] == _Context().agent_id


async def test_read_pages_utf8_text_and_preserves_binary_directory_shapes() -> None:
    class _Files(_FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.mode = "text"

        async def read(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("read", args, kwargs))
            path = kwargs["path"]
            if self.mode == "dir":
                return {
                    "type": "directory",
                    "path": "",
                    "entries": [],
                    "revision": 6,
                }
            if path == "assets/logo.png":
                return {
                    "type": "file",
                    "path": path,
                    "content": "iVBORw0KGgo=",
                    "encoding": "base64",
                    "size": 8,
                    "revision": 6,
                }
            return {
                "type": "file",
                "path": path,
                "content": "".join(f"line-{i}\n" for i in range(300)),
                "encoding": "utf-8",
                "size": 2400,
                "revision": 6,
            }

    client = _Files()
    tools = _tools(client)
    first = json.loads(
        await tools.read(
            {"draft_id": "draft-1", "path": "scripts/run.py"}, call_id="c1"
        )
    )
    assert first["revision"] == 6
    assert first["total_lines"] == 300
    assert first["truncated"] is False
    assert first["next_offset_line"] == 300
    assert first["content"] == "".join(f"line-{i}\n" for i in range(300))

    explicit = json.loads(
        await tools.read(
            {
                "draft_id": "draft-1",
                "path": "scripts/run.py",
                "limit_lines": 200,
            },
            call_id="c2",
        )
    )
    assert explicit["truncated"] is True
    assert explicit["next_offset_line"] == 200
    rest = json.loads(
        await tools.read(
            {
                "draft_id": "draft-1",
                "path": "scripts/run.py",
                "offset_line": explicit["next_offset_line"],
                "limit_lines": 200,
            },
            call_id="c2b",
        )
    )
    assert rest["truncated"] is False
    assert rest["next_offset_line"] == 300
    assert explicit["content"] + rest["content"] == "".join(
        f"line-{i}\n" for i in range(300)
    )

    beyond = json.loads(
        await tools.read(
            {
                "draft_id": "draft-1",
                "path": "scripts/run.py",
                "offset_line": 999,
            },
            call_id="c3",
        )
    )
    assert beyond["content"] == ""
    assert beyond["truncated"] is False
    assert beyond["total_lines"] == 300

    binary = json.loads(
        await tools.read(
            {"draft_id": "draft-1", "path": "assets/logo.png"}, call_id="c4"
        )
    )
    assert binary == {
        "type": "file",
        "path": "assets/logo.png",
        "content": "iVBORw0KGgo=",
        "encoding": "base64",
        "size": 8,
        "revision": 6,
    }

    client.mode = "dir"
    directory = json.loads(
        await tools.read({"draft_id": "draft-1"}, call_id="c5")
    )
    assert directory == {
        "type": "directory",
        "path": "",
        "entries": [],
        "revision": 6,
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"offset_line": -1},
        {"offset_line": "0"},
        {"offset_line": True},
        {"limit_lines": 0},
        {"limit_lines": 2001},
        {"limit_lines": "10"},
        {"limit_lines": False},
    ],
)
async def test_read_rejects_invalid_paging_parameters_before_http(
    arguments: dict[str, Any],
) -> None:
    client = _FakeClient()
    payload = await _payload(
        _tools(client).read(
            {"draft_id": "draft-1", "path": "SKILL.md", **arguments},
            call_id="c1",
        )
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert client.calls == []


async def test_get_and_status_use_the_run_agent_scope() -> None:
    client = _FakeClient()
    tools = _tools(client)
    await tools.get({"draft_id": "draft-1"}, call_id="c1")
    await tools.status({"draft_id": "draft-1"}, call_id="c2")
    assert [call[0] for call in client.calls] == ["metadata", "status"]
    for _, _, kwargs in client.calls:
        assert kwargs["tenant_id"] == "tenant-a"
        assert kwargs["owner_user_id"] == _Context().owner_user_id
        assert kwargs["agent_id"] == _Context().agent_id


async def test_draft_id_and_key_must_identify_the_same_draft() -> None:
    """同时给出 draft_id 与 key 时先校验归属；不一致显式报错，不静默选一个。"""

    class _Keyed(_FakeClient):
        async def metadata(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("metadata", args, kwargs))
            draft_id = str(args[0]) if args else ""
            key = "weather-query" if draft_id == "draft-1" else "other-skill"
            return {"id": draft_id, "key": key, "revision": 3}

    client = _Keyed()
    payload = await _payload(
        _tools(client).get(
            {"draft_id": "draft-2", "key": "weather-query"}, call_id="c1"
        )
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "draft-2" in payload["error"]["message"]
    assert "weather-query" in payload["error"]["message"]
    assert [call[0] for call in client.calls] == ["metadata"]

    client = _Keyed()
    matched = json.loads(
        await _tools(client).get(
            {"draft_id": "draft-1", "key": "weather-query"}, call_id="c2"
        )
    )
    assert matched["draft_id"] == "draft-1"
    assert [call[0] for call in client.calls] == ["metadata", "metadata"]


async def test_submit_binds_agent_and_passes_version() -> None:
    client = _FakeClient()
    tools = _tools(client)
    await tools.submit(
        {"draft_id": "draft-1", "expected_revision": 3, "version": "1.2.0"}, call_id="c1"
    )
    _, args, kwargs = client.calls[0]
    assert args == ("draft-1",)
    assert kwargs["expected_revision"] == 3
    assert kwargs["version"] == "1.2.0"
    assert kwargs["submitted_agent_id"] == _Context().agent_id
    assert kwargs["submitted_channel"] is None


async def test_draft_errors_surface_as_stable_error_results() -> None:
    class _Conflict(_FakeClient):
        async def write(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise DraftShellError(
                "DRAFT_FILE_NOT_FOUND",
                "draft file not found",
                data={"path": "SKILL.md", "draft_id": "d", "repair": "read the root"},
            )

    payload = await _payload(
        _tools(_Conflict()).write(
            {"draft_id": "d", "path": "SKILL.md", "content": "x", "expected_revision": 1},
            call_id="c1",
        )
    )
    assert payload["error"]["code"] == "DRAFT_FILE_NOT_FOUND"
    assert payload["error"]["detail"] == {
        "path": "SKILL.md",
        "draft_id": "d",
        "repair": "read the root",
    }


async def test_write_requires_expected_revision() -> None:
    payload = await _payload(
        _tools(_FakeClient()).write(
            {"draft_id": "d", "path": "SKILL.md", "content": "x"}, call_id="c1"
        )
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    message = payload["error"]["message"]
    assert "missing expected_revision" in message
    assert "positive integer" not in message
    assert "key" in message


async def test_missing_and_invalid_expected_revision_have_distinct_messages() -> None:
    client = _FakeClient()
    tools = _tools(client)

    missing = await _payload(
        tools.submit({"draft_id": "d", "version": "1.0.0"}, call_id="c1")
    )
    assert missing["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "missing expected_revision" in missing["error"]["message"]
    assert "positive integer" not in missing["error"]["message"]

    invalid = await _payload(
        tools.write(
            {"draft_id": "d", "path": "SKILL.md", "content": "x", "expected_revision": 0},
            call_id="c2",
        )
    )
    assert invalid["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "positive integer" in invalid["error"]["message"]
    assert "missing expected_revision" not in invalid["error"]["message"]

    explicit = await tools.write(
        {"draft_id": "draft-1", "path": "SKILL.md", "content": "x", "expected_revision": 9},
        call_id="c3",
    )
    assert json.loads(explicit)["call"] == "write"
    assert client.calls[-1][2]["expected_revision"] == 9


async def test_client_uses_internal_service_header_and_contract_paths() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": {"revision": 2, "draft_id": "d-1"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ConsoleSkillDraftClient("http://console:8000", service_token="tok", client=http)
        await client.write(
            "d-1",
            tenant_id="t",
            owner_user_id="u",
            agent_id="a",
            path="SKILL.md",
            content="hello",
            expected_revision=1,
        )
        await client.status("d-1", tenant_id="t", owner_user_id="u", agent_id="a")

    write, status = seen
    assert write.method == "PUT"
    assert write.url.path == "/internal/skills/drafts/d-1/files"
    assert write.headers["X-Internal-Service"] == "tok"
    assert json.loads(write.content)["expected_revision"] == 1
    assert status.method == "GET"
    assert status.url.path == "/internal/skills/drafts/d-1/status"
    assert status.url.params["owner_user_id"] == "u"
    assert status.url.params["agent_id"] == "a"


async def test_client_apply_encodes_binary_members_and_keeps_text_members() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": {"revision": 2}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ConsoleSkillDraftClient("http://console:8000", client=http)
        await client.apply(
            "d-1",
            tenant_id="t",
            owner_user_id="u",
            agent_id="a",
            expected_revision=1,
            changes=(
                DraftShellChange(path="SKILL.md", content="中文".encode()),
                DraftShellChange(path="assets/logo.bin", content=bytes(range(256))),
            ),
        )

    body = json.loads(seen[0].content)
    assert body["changes"][0] == {"path": "SKILL.md", "content": "中文"}
    assert "content" not in body["changes"][1]
    assert base64.b64decode(body["changes"][1]["content_base64"]) == bytes(range(256))


async def test_client_maps_console_error_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "code": "DRAFT_REVISION_CONFLICT",
                "msg": "stale",
                "data": {"draft_id": "d-1", "repair": "refresh and retry"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ConsoleSkillDraftClient("http://console:8000", client=http)
        with pytest.raises(DraftShellError) as caught:
            await client.submit(
                "d-1",
                tenant_id="t",
                owner_user_id="u",
                agent_id="a",
                expected_revision=1,
                version=None,
                default_script=None,
                submitted_agent_id=None,
                submitted_channel=None,
            )
    assert caught.value.code == "DRAFT_REVISION_CONFLICT"
    assert caught.value.data == {"draft_id": "d-1", "repair": "refresh and retry"}


class _FakePackages:
    """导入用的附件读取器替身：直接返回构造好的压缩包字节。"""

    def __init__(self, data: bytes | Exception) -> None:
        self._data = data
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def read(self, artifact_id: object, **kwargs: Any) -> bytes:
        self.calls.append((artifact_id, kwargs))
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class _FakeCatalog:
    def __init__(self, package: PackageArchive | None) -> None:
        self._package = package
        self.calls: list[str] = []

    async def raw_package(self, skill_key: str) -> PackageArchive | None:
        self.calls.append(skill_key)
        return self._package


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members:
            archive.writestr(name, data)
    return buffer.getvalue()


def _import_tools(client: Any, packages: Any) -> SkillDraftTools:
    return SkillDraftTools(client, _Context(), packages=packages)


async def test_import_writes_every_member_in_one_cas() -> None:
    """导入 = 一次 apply：包内文件逐个成 change，revision 走 key 解析到的当前值。"""
    client = _FakeClient()
    packages = _FakePackages(
        _zip_bytes([("SKILL.md", "# 用这个包写的 skill\n".encode()), ("scripts/run.py", b"print(1)\n")])
    )
    payload = json.loads(
        await _import_tools(client, packages).import_package(
            {"key": "weak-pwd-manager", "artifact_id": "artifact-1"}, call_id="c1"
        )
    )
    assert [call[0] for call in client.calls] == ["create", "apply"]
    _, args, kwargs = client.calls[1]
    assert args == ("draft-1",)
    assert kwargs["expected_revision"] == 4
    assert kwargs["tenant_id"] == "tenant-a"
    assert [change.path for change in kwargs["changes"]] == ["SKILL.md", "scripts/run.py"]
    assert packages.calls == [
        ("artifact-1", {"tenant_id": "tenant-a", "owner_user_id": _Context().owner_user_id})
    ]
    assert payload["draft_id"] == "draft-1"
    assert payload["artifact_id"] == "artifact-1"
    assert payload["imported_files"] == ["SKILL.md", "scripts/run.py"]
    assert payload["revision"] == 5


async def test_import_from_effective_skill_reads_the_snapshot_package() -> None:
    """基于已生效 Skill 建草稿：直接取当前 Run 快照包，不经过导出工具/授权。"""
    client = _FakeClient()
    catalog = _FakeCatalog(
        PackageArchive(
            content=_zip_bytes(
                [
                    ("SKILL.md", b"# base\n"),
                    ("scripts/run.py", b"print(1)\n"),
                    ("assets/logo.png", bytes(range(16))),
                ]
            ),
            checksum="sha256:" + "a" * 64,
            version="1.2.3",
        )
    )
    tools = SkillDraftTools(client, _Context(), catalog=catalog)

    payload = json.loads(
        await tools.import_package(
            {"key": "base-copy", "skill_key": "base-skill"}, call_id="c1"
        )
    )

    assert catalog.calls == ["base-skill"]
    assert [call[0] for call in client.calls] == ["create", "apply"]
    assert [change.path for change in client.calls[1][2]["changes"]] == [
        "SKILL.md",
        "scripts/run.py",
        "assets/logo.png",
    ]
    assert payload["skill_key"] == "base-skill"
    assert payload["version"] == "1.2.3"
    assert payload["imported_files"] == ["SKILL.md", "scripts/run.py", "assets/logo.png"]
    assert "artifact_id" not in payload


async def test_import_from_missing_effective_skill_reports_not_effective() -> None:
    client = _FakeClient()
    tools = SkillDraftTools(client, _Context(), catalog=_FakeCatalog(None))

    payload = await _payload(
        tools.import_package({"key": "base-copy", "skill_key": "missing"}, call_id="c1")
    )

    assert payload["error"]["code"] == "SKILL_NOT_EFFECTIVE"
    assert not [call for call in client.calls if call[0] == "apply"]


async def test_import_requires_a_nonempty_source_before_reading_or_writing() -> None:
    client = _FakeClient()
    packages = _FakePackages(b"")
    tools = _import_tools(client, packages)
    payload = await _payload(
        tools.import_package({"key": "copy", "skill_key": " ", "artifact_id": " "}, call_id="c1")
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "one of artifact_id or skill_key is required" in payload["error"]["message"]
    assert packages.calls == client.calls == []


async def test_import_rejects_artifact_id_and_skill_key_together() -> None:
    client = _FakeClient()
    tools = SkillDraftTools(
        client,
        _Context(),
        packages=_FakePackages(_zip_bytes([("SKILL.md", b"x")])),
        catalog=_FakeCatalog(None),
    )

    payload = await _payload(
        tools.import_package(
            {"key": "base-copy", "artifact_id": "artifact-1", "skill_key": "base"},
            call_id="c1",
        )
    )

    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "mutually exclusive" in payload["error"]["message"]
    assert client.calls == []


async def test_import_with_draft_id_requires_explicit_expected_revision() -> None:
    """按 draft_id 寻址时不再额外取元信息：缺失直接给出可修正提示并保留 CAS。"""
    client = _FakeClient()
    tools = _import_tools(client, _FakePackages(_zip_bytes([("SKILL.md", b"x")])))
    payload = await _payload(
        tools.import_package({"draft_id": "draft-1", "artifact_id": "artifact-1"}, call_id="c1")
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "missing expected_revision" in payload["error"]["message"]
    assert [call[0] for call in client.calls] == []

    payload = json.loads(
        await tools.import_package(
            {
                "draft_id": "draft-1",
                "artifact_id": "artifact-1",
                "expected_revision": 4,
            },
            call_id="c2",
        )
    )
    assert payload["imported_files"] == ["SKILL.md"]
    assert [call[0] for call in client.calls] == ["apply"]


async def test_import_surfaces_reader_errors_without_writing() -> None:
    from muad_agent_runtime.application.draft_import import PackageImportError

    client = _FakeClient()
    tools = _import_tools(
        client,
        _FakePackages(PackageImportError("COMMON_VALIDATION_ERROR", "只有压缩包能导入草稿")),
    )
    payload = await _payload(
        tools.import_package(
            {"key": "weak-pwd-manager", "artifact_id": "artifact-1"}, call_id="c1"
        )
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert "压缩包" in payload["error"]["message"]
    assert client.calls == []


async def test_import_rejects_an_illegal_member_before_any_write() -> None:
    client = _FakeClient()
    tools = _import_tools(client, _FakePackages(_zip_bytes([("../escape.py", b"x")])))
    payload = await _payload(
        tools.import_package(
            {"key": "weak-pwd-manager", "artifact_id": "artifact-1"}, call_id="c1"
        )
    )
    assert payload["error"]["code"] == "DRAFT_PATH_INVALID"
    assert client.calls == []


async def test_import_without_reader_is_an_explicit_error() -> None:
    payload = await _payload(
        _tools(_FakeClient()).import_package(
            {"key": "weak-pwd-manager", "artifact_id": "artifact-1"}, call_id="c1"
        )
    )
    assert payload["error"]["code"] == "COMMON_INTERNAL_ERROR"


async def test_archive_by_id_and_key_use_the_same_conditional_contract() -> None:
    draft_id = "00000000-0000-0000-0000-000000000021"
    etag = f'"{draft_id}-r4"'
    context = _Context()
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        unchanged = request.headers.get("If-None-Match") == etag
        return httpx.Response(
            304 if unchanged else 200,
            content=b"" if unchanged else b"zip",
            headers={
                "X-Draft-Id": draft_id,
                "X-Draft-Key": "demo",
                "X-Draft-Agent-Id": context.agent_id,
                "X-Draft-Revision": "4",
                "ETag": etag,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = ConsoleSkillDraftClient("http://console.test", client=http)
        tools = SkillDraftTools(client, context)
        archive = await tools.archive(draft_id=draft_id)
        unchanged = await tools.archive(key="demo", if_none_match=archive.etag)
        reviewed = await tools.review_archive("demo")

    assert archive.content == b"zip"
    assert unchanged.content is None
    assert unchanged.draft_id == archive.draft_id == draft_id
    assert unchanged.revision == archive.revision == 4
    assert reviewed.zip_bytes == archive.content and reviewed.revision == archive.revision
    assert requests[0].url.path.endswith(f"/{draft_id}/archive")
    assert requests[1].url.path.endswith("/by-key/demo/review-archive")
    assert requests[1].url.params["owner_user_id"] == context.owner_user_id


async def test_delete_whole_draft_requires_and_forwards_expected_revision() -> None:
    client = _FakeClient()
    tools = _tools(client)
    with pytest.raises(ToolError) as missing:
        await tools.delete({"draft_id": "draft-1"}, call_id="c1")
    assert "delete: missing expected_revision" in missing.value.message
    with pytest.raises(ToolError) as invalid:
        await tools.delete(
            {"draft_id": "draft-1", "expected_revision": 0}, call_id="c1"
        )
    assert "positive integer" in invalid.value.message
    await tools.delete(
        {"draft_id": "draft-1", "expected_revision": 4}, call_id="c1"
    )
    name, _, kwargs = client.calls[-1]
    assert name == "delete"
    assert kwargs["expected_revision"] == 4


async def test_delete_file_missing_and_invalid_expected_revision_are_distinct() -> None:
    client = _FakeClient()
    tools = _tools(client)
    with pytest.raises(ToolError) as missing:
        await tools.delete(
            {"draft_id": "draft-1", "path": "scripts/run.py"}, call_id="c1"
        )
    assert "delete: missing expected_revision" in missing.value.message
    with pytest.raises(ToolError) as invalid:
        await tools.delete(
            {"draft_id": "draft-1", "path": "scripts/run.py", "expected_revision": 0},
            call_id="c1",
        )
    assert "positive integer" in invalid.value.message
    await tools.delete(
        {"draft_id": "draft-1", "path": "scripts/run.py", "expected_revision": 4},
        call_id="c1",
    )
    name, _, kwargs = client.calls[-1]
    assert name == "delete_file"
    assert kwargs["expected_revision"] == 4
    assert kwargs["path"] == "scripts/run.py"
