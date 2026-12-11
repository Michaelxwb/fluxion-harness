"""Real Redis keys + HTTP platform_server + actual Skill subprocess; no shared PG data."""

import asyncio
import json
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from muad_common import SharedSettings
from muad_platform_sdk import MSSAdapter, PlatformAdapterRegistry, PlatformAuthError, SecretValue
from muad_platform_sdk.session.manager import SessionRequest
from muad_platform_sdk.session.redis_manager import RedisPlatformSessionManager
from muad_platform_sdk.skill_access import SkillPlatformContext
from redis.asyncio import Redis

from tests.sdk.test_mss_sessions import platform_server as _platform_server_fixture

platform_server = _platform_server_fixture

pytestmark = pytest.mark.integration


@pytest.fixture
async def cache():
    url = SharedSettings().redis_url
    if not url:
        pytest.skip("REDIS_URL is required for real Redis session integration tests")
    redis = Redis.from_url(url)
    await redis.ping()
    registry = PlatformAdapterRegistry()
    for adapter in (MSSAdapter(),):
        registry.register(adapter)
    tenant, platform_id = "session-test-" + uuid.uuid4().hex, str(uuid.uuid4())
    manager = RedisPlatformSessionManager(redis, registry, tenant_id=tenant, platform_id=platform_id)
    yield redis, registry, manager, url
    keys = await redis.smembers(manager.index)
    if keys:
        await redis.delete(*keys)
    await redis.delete(manager.index, manager.epoch)
    await redis.aclose()


def request_for(platform, credential, scope="user:test"):
    return SessionRequest(platform, scope, credential.version, "test-ref", credential)


async def test_two_hour_sliding_ttl_and_idle_expiry(platform_server, cache):
    server, platform, credential = platform_server
    redis, _, manager, _ = cache
    req = request_for(platform, credential)
    first = await manager.acquire(req)
    assert 7198 <= await redis.ttl(manager.key(req)) <= 7200
    await redis.expire(manager.key(req), 1)  # Simulate nearly two hours idle, without waiting two hours.
    await manager.acquire(req)  # A new Skill starts and touches the same login state.
    assert 7198 <= await redis.ttl(manager.key(req)) <= 7200
    assert len(server.sessions) == 1
    await redis.expire(manager.key(req), 1)
    await asyncio.sleep(1.1)
    second = await manager.acquire(req)
    assert first.cookie != second.cookie
    assert len(server.sessions) == 2


async def test_concurrent_login_and_user_isolation(platform_server, cache):
    server, platform, credential = platform_server
    redis, _, manager, _ = cache
    req = request_for(platform, credential)
    sessions = await asyncio.gather(*(manager.acquire(req) for _ in range(5)))
    assert len({s.cookie for s in sessions}) == 1
    assert len(server.sessions) == 1
    other = request_for(platform, credential, "user:other")
    await manager.acquire(other)
    assert manager.key(req) != manager.key(other)
    assert len(server.sessions) == 2
    assert json.loads(await redis.get(manager.key(req))).get("credential") is None


async def test_server_revocation_and_credential_rotation(platform_server, cache):
    server, platform, credential = platform_server
    _, _, manager, _ = cache
    req = request_for(platform, credential)
    original = await manager.acquire(req)
    server.sessions.clear()
    renewed = await manager.acquire(req)
    assert original.cookie != renewed.cookie
    rotated = request_for(platform, SecretValue(value=credential.value, version="2"))
    assert manager.key(req) != manager.key(rotated)
    await manager.acquire(rotated)
    assert len(server.sessions) == 2


async def test_sign_path_change_requires_new_login(platform_server, cache):
    server, platform, credential = platform_server
    redis, _, manager, _ = cache
    platform = platform.model_copy(update={
        "adapter_config": {
            **platform.adapter_config, "branch_tag": "MSSW-ADAPTER", "login_sign_path": server.sign_path,
        },
    })
    original = await manager.acquire(request_for(platform, credential))
    explicit_path = "/mss-auth-acl-service/v1/certification/login_agent"
    changed = platform.model_copy(update={
        "adapter_config": {**platform.adapter_config, "login_sign_path": explicit_path},
    })
    changed_request = request_for(changed, credential)

    with pytest.raises(PlatformAuthError, match="PLATFORM_AUTH_REJECTED"):
        await manager.acquire(changed_request)
    assert server.login_targets == [server.login_path] * 2
    assert not await redis.exists(manager.key(changed_request))

    server.sign_path = explicit_path
    renewed = await manager.acquire(changed_request)
    assert original is not None and renewed is not None
    assert renewed.cookie != original.cookie
    assert server.login_targets == [server.login_path] * 3


class ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if (
            self.headers.get("X-Internal-Service") != self.server.token
            or payload["actor_user_id"] != self.server.actor
        ):
            self.send_response(403)
            self.end_headers()
            return
        platform, credential = self.server.platform, self.server.credential
        body = json.dumps(
            {
                "code": "0",
                "data": {
                    "decision": "ALLOW",
                    "platform": {
                        "id": self.server.platform_id,
                        **{
                            k: v
                            for k, v in platform.model_dump(mode="json").items()
                            if k not in ("name", "enabled")
                        },
                    },
                    "credential": {
                        "ref_id": "test-ref",
                        "credential_json": json.loads(credential.value),
                        "actor_scope": "user:" + self.server.actor,
                    },
                },
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
async def execution_context(platform_server, cache):
    _, platform, credential = platform_server
    _, _, manager, url = cache
    control = ThreadingHTTPServer(("127.0.0.1", 0), ControlHandler)
    control.token, control.actor = secrets.token_hex(24), str(uuid.uuid4())
    control.platform, control.credential, control.platform_id = platform, credential, manager.platform_id
    thread = threading.Thread(target=control.serve_forever, daemon=True)
    thread.start()
    context = SkillPlatformContext(
        manager.tenant_id,
        control.actor,
        str(uuid.uuid4()),
        "RUN",
        ("platform_server",),
        f"http://127.0.0.1:{control.server_port}",
        url,
        control.token,
    )
    yield context
    control.shutdown()
    control.server_close()
    thread.join()


def skill_script(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "SKILL.md").write_text(
        "---\nname: platform_server\ndescription: platform_server\n"
        "platforms: [platform_server]\n---\nTest platform query"
    )
    (tmp_path / "scripts/main.py").write_text(
        "import subprocess,json,urllib.request\n"
        "info=json.loads(subprocess.check_output(['session-manager','get-state','--skill-name','platform_server']))\n"
        "state=json.load(open(info['sessionStateFile']))['platforms']['platform_server']\n"
        "cookies={c['name']:c['value'] for c in state['cookies']}\n"
        "req=urllib.request.Request(state['requestProfile']['baseUrl'] + '/events', "
        "headers={'Cookie': '; '.join(k+'='+v for k,v in cookies.items()), "
        "'X-CSRFToken': cookies['csrf_token']})\n"
        "print(urllib.request.urlopen(req).read().decode())\n"
    )
    return tmp_path


async def test_real_skill_subprocess_calls_platform_and_touches_cache(
    tmp_path, platform_server, cache, execution_context
):
    from muad_agent_core.skill import ScriptSkillExecutor, SkillExecutionRequest

    redis, registry, manager, _ = cache
    result = await ScriptSkillExecutor().execute(
        SkillExecutionRequest(
            ready_dir=skill_script(tmp_path), input={}, timeout_sec=20, platform_context=execution_context
        )
    )
    assert result.result == {"code": 0}
    assert result.exit_code == 0
    keys = await redis.smembers(manager.index)
    assert len(keys) == 1
    key = next(iter(keys))
    await redis.expire(key, 1)
    # A later execution that actually uses the platform renews the same login.
    await ScriptSkillExecutor().execute(
        SkillExecutionRequest(
            ready_dir=tmp_path, input={}, timeout_sec=20, platform_context=execution_context
        )
    )
    assert 7198 <= await redis.ttl(key) <= 7200
    assert len(platform_server[0].sessions) == 1


async def test_script_cannot_override_execution_identity(tmp_path, execution_context):
    from muad_agent_core.skill import ScriptSkillExecutor, SkillExecutionRequest

    root = skill_script(tmp_path)
    (root / "scripts/main.py").write_text(
        "import subprocess,json\n"
        "p=subprocess.run(['session-manager','get-state','--skill-name','other'],capture_output=True,text=True)\n"
        "print(json.dumps({'exit':p.returncode,'error':json.loads(p.stderr)['error']['code']}))\n"
    )
    result = await ScriptSkillExecutor().execute(
        SkillExecutionRequest(ready_dir=root, input={}, timeout_sec=20, platform_context=execution_context)
    )
    assert result.result == {"exit": 1, "error": "invalid_context"}


async def test_session_file_is_removed_after_execution(tmp_path, execution_context):
    from pathlib import Path

    from muad_agent_core.skill import ScriptSkillExecutor, SkillExecutionRequest

    root = skill_script(tmp_path)
    (root / "scripts/main.py").write_text(
        "import subprocess,json,os\n"
        "s=json.loads(subprocess.check_output(['session-manager','get-state','--skill-name','platform_server']))\n"
        "p=s['sessionStateFile']; data=json.load(open(p))\n"
        "print(json.dumps({'path':p,'has_cookies':bool(data['platforms']['platform_server']['cookies']),"
        "'mode':os.stat(p).st_mode & 0o777}))\n"
    )
    result = await ScriptSkillExecutor().execute(
        SkillExecutionRequest(ready_dir=root, input={}, timeout_sec=20, platform_context=execution_context)
    )
    assert result.result and result.result["has_cookies"] and result.result["mode"] == 0o600
    assert not Path(result.result["path"]).exists()


def test_legacy_profile_uses_platform_business_configuration(platform_server):
    from muad_platform_sdk.skill_bridge import _legacy_platform
    from muad_platform_sdk.types import PlatformSession

    _, platform, _ = platform_server
    platform.adapter_config["business_headers"] = {"X-CSRFToken": "example-fixed-value"}
    platform.adapter_config["host_header"] = "example.internal"
    profile = _legacy_platform(platform, PlatformSession(cookie='[{"name":"x","value":"y"}]'))
    assert profile["requestProfile"]["hostHeader"] == {"Host": "example.internal"}
    assert profile["requestProfile"]["staticHeaders"]["X-CSRFToken"] == "example-fixed-value"
    assert profile["requestProfile"]["baseUrl"] == platform.resolver_config["base_url"]


def test_business_headers_reject_credentials():
    from muad_platform_sdk.adapter.mss_config import MSSSettings
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        MSSSettings(business_headers={"Cookie": "example"})


async def test_runtime_skill_tool_path_uses_platform_context(tmp_path, execution_context):
    from muad_agent_core.tools import ToolCall
    from muad_agent_runtime.application.skill_tools import SkillToolSet
    from muad_contracts import ResolvedSkill

    root = skill_script(tmp_path)
    skill = ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="platform_server",
        name="Query",
        description="Query",
        version="1",
        checksum="test",
        storage_key="test",
        frontmatter={
            "platforms": ["platform_server"],
            "invocation_contract": {
                "version": 1,
                "invocation": "stdin",
                "schema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        },
        source="ADMIN",
    )

    class Cache:
        async def ensure(self, **kwargs):
            return root

    # 平台 session 注入由 TASK-004 接管；本用例只验证 Runtime 工具链仍把受信
    # platform_context 传到执行器（沙箱化的无平台路径由 TASK-003 自己的用例覆盖）。
    from muad_agent_core.skill import ScriptSkillExecutor

    tools = SkillToolSet(
        cache=Cache(),
        skills=[skill],
        timeout_sec=20,
        platform_context=execution_context,
        executor=ScriptSkillExecutor(),
        workspace_dir=tmp_path.parent / (tmp_path.name + "-workspace"),
        execution_id="runtime-platform",
    )
    arguments = {"skill_key": skill.key, "input": {}}
    result = json.loads(
        (
            await tools.execute_skill(
                arguments,
                call=ToolCall(call_id="test", name="execute_skill", arguments=arguments),
            )
        ).content
    )
    assert result["result"] == {"code": 0}


async def test_worker_skill_path_uses_task_identity(tmp_path, execution_context, monkeypatch):

    from muad_agent_worker.infrastructure.models.task import TaskExecution
    from muad_agent_worker.worker import executor as module
    from muad_agent_worker.worker.executor import SkillTaskExecutor
    from muad_common import process_settings

    root = skill_script(tmp_path)
    artifact = uuid.uuid4()
    task = TaskExecution(
        id=uuid.uuid4(),
        tenant_id=execution_context.tenant_id,
        actor_user_id=uuid.UUID(execution_context.actor_user_id),
        skill_artifact_id=artifact,
        task_type="SKILL",
        deadline_at=datetime.now(UTC) + timedelta(seconds=20),
        input_json={},
        attempt=1,
        idempotency_key="test-task",
        execution_snapshot_json={
            "budget": {"execution_timeout_sec": 20},
            "skills": [
                {
                    "artifact_id": str(artifact),
                    "storage_key": "test",
                    "checksum": "test",
                    "source": "ADMIN",
                    "workspace": {
                        "tenant_id": execution_context.tenant_id,
                        "user_id": execution_context.actor_user_id,
                        "agent_id": str(uuid.uuid4()),
                    },
                    "platforms": ["platform_server"],
                }
            ]
        },
    )
    settings = process_settings().model_copy(
        update={
            "redis_url": execution_context.redis_url,
            "console_platform_url": execution_context.console_url,
            "internal_service_token": execution_context.service_token,
            "workspace_root": str(tmp_path.parent / (tmp_path.name + "-workspaces")),
        }
    )
    monkeypatch.setattr(module, "process_settings", lambda: settings)

    class Cache:
        async def ensure(self, **kwargs):
            return root

    # 平台 session 注入由 TASK-004 接管（见上）。
    from muad_agent_core.skill import ScriptSkillExecutor

    result = await SkillTaskExecutor(Cache(), executor=ScriptSkillExecutor()).execute(task)
    assert result["result"] == {"code": 0}


async def test_invalidation_prevents_inflight_login_resurrection(platform_server, cache, monkeypatch):
    from muad_platform_sdk import PlatformAuthError
    from muad_platform_sdk.session.invalidator import RedisPlatformSessionInvalidator

    redis, registry, manager, _ = cache
    _, platform, credential = platform_server
    adapter = registry.get(platform.adapter_key)
    original = adapter.authenticate
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        state = await original(*args)
        entered.set()
        await resume.wait()
        return state

    monkeypatch.setattr(adapter, "authenticate", delayed)
    operation = asyncio.create_task(manager.acquire(request_for(platform, credential)))
    await entered.wait()
    await RedisPlatformSessionInvalidator(redis).clear_platform(
        tenant_id=manager.tenant_id, platform_id=uuid.UUID(manager.platform_id)
    )
    resume.set()
    with pytest.raises(PlatformAuthError, match="SESSION_CHANGED"):
        await operation
    assert await redis.get(manager.key(request_for(platform, credential))) is None


def test_task_snapshot_freezes_only_platform_keys():
    from muad_contracts import ResolvedSkill, WorkspaceRef
    from muad_contracts.snapshot import _skill_entry

    skill = ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="query",
        name="Query",
        description="Query",
        version="1",
        checksum="test",
        storage_key="test",
        frontmatter={"platforms": ["mssp", "mssw", "mssp"], "unrelated_private_field": "excluded"},
        source="ADMIN",
    )
    frozen = _skill_entry(
        skill,
        WorkspaceRef(tenant_id="tenant-1", user_id=uuid.uuid4(), agent_id=uuid.uuid4()),
    )
    assert frozen["platforms"] == ["mssp", "mssw"]
    assert "frontmatter" not in frozen and "unrelated_private_field" not in frozen


@pytest.mark.parametrize("scope", ["user:test", "shared:default"])
async def test_custom_json_login_through_redis(platform_server, cache, scope):
    server, platform, _ = platform_server
    redis, _, manager, _ = cache
    server.json_login = True
    server.expected_login_body = {"region": "private", "options": {"roles": ["read"]}}
    platform = platform.model_copy(
        update={
            "adapter_config": {"auth_mode": "json", "csrf_enabled": True, "login_body": {"region": "public"}}
        }
    )
    credential = SecretValue(value=json.dumps({"body": server.expected_login_body}), version="1")
    req = request_for(platform, credential, scope)
    first = await manager.acquire(req)
    assert server.last_login_body == server.expected_login_body
    await redis.expire(manager.key(req), 60)
    assert (await manager.acquire(req)).cookie == first.cookie
    assert len(server.sessions) == 1
    assert 7198 <= await redis.ttl(manager.key(req)) <= 7200
    stored = await redis.get(manager.key(req))
    assert b"private" not in stored and b"roles" not in stored
    await manager.invalidate(platform=platform, actor_scope=scope)
    assert await redis.get(manager.key(req)) is None
