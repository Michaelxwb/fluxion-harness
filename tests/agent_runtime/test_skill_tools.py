import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import yaml
from muad_agent_core.agent import AgentPolicy, AgentRunner, AgentRunRequest, AgentRunStatus
from muad_agent_core.hooks import HookPipeline
from muad_agent_core.model import (
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelToolCall,
)
from muad_agent_core.model.openai_provider import OpenAICompatibleProvider
from muad_agent_core.prompt import MAX_CATALOG_ENTRIES
from muad_agent_core.sandbox import DevUnsafeRunner
from muad_agent_core.skill import (
    SandboxedSkillExecutor,
    SkillExecutionError,
    SkillExecutionResult,
    SkillExecutionStatus,
)
from muad_agent_core.tools import (
    FailureLayer,
    ToolCall,
    ToolCapability,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolRegistry,
    ToolResult,
)
from muad_agent_runtime.application.attachments.tool_results import ArtifactResultWriter
from muad_agent_runtime.application.draft_authorization import DraftAction, DraftActionAuthorization
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorRequest,
    ExecutorRunContext,
    ToolCallRecorder,
    build_registry,
)
from muad_agent_runtime.application.skill_tools import EXECUTE_SKILL_TOOL, EXECUTE_TOOL, build_skill_registry
from muad_agent_tools.runtime.skills import SEARCH_SKILL_RESOURCE_TOOL
from muad_agent_tools.shared.skills import LOAD_SKILL_TOOL, READ_SKILL_RESOURCE_TOOL, SEARCH_SKILLS_TOOL
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_contracts import DeliveryRouteInput, ResolvedAgent, ResolvedModel, ResolvedSkill, ToolRetrySafety
from muad_contracts.platform_settings import ToolResultSettings
from muad_contracts.resolve import EXECUTION_EXPORT_SKILL_KEY
from muad_contracts.skill_invocation import MAX_SKILL_ARGV_ITEMS
from muad_skill_sdk.skill_resources import (
    MAX_CONTEXT_LINES,
    RESOURCE_PAGE_BYTES,
    RESOURCE_PAGE_LINES,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

#: 外置阈值只从 schema 取（TASK-011 收敛：源码里不再有第二套默认常量）。
TOOL_RESULT_ARTIFACT_BYTES = ToolResultSettings().persist_threshold_bytes


def _dev_executor() -> SandboxedSkillExecutor:
    """测试用显式 dev-unsafe：真实子进程，无 bwrap 的 macOS 也能验证执行链路。"""
    return SandboxedSkillExecutor(runner=DevUnsafeRunner(), dev_unsafe=True)

SKILL_KEY = "demo-skill"
STORAGE_KEY = "skills/demo-skill/1.0.0/skill.zip"
SKILL_MD = """---
name: demo-skill
description: demo skill for runtime tests
execution: sync
platform_label: Demo
---

# Demo Skill

Run scripts/main.py when the user asks.
"""
MAIN_SCRIPT = (
    "import json, sys\n"
    "payload = json.load(sys.stdin)\n"
    "print(json.dumps({'echo': payload, 'script': 'main'}))\n"
)
OTHER_SCRIPT = "import json\nprint(json.dumps({'script': 'other'}))\n"
ARGV_CONTRACT = {
    "version": 1,
    "invocation": "argv",
    # 归一化会补全未声明的可选字段，与导入/持久化契约保持一致。
    "command_field": None,
    "action_field": None,
    "schema": {
        "type": "object",
        "properties": {
            "company-id": {"type": "string", "pattern": "^[0-9]+$"},
            "no-wecom-push": {"type": "boolean"},
            "days": {"type": "integer", "minimum": 1},
        },
        "required": ["company-id"],
        "additionalProperties": False,
    },
}
STDIN_CONTRACT = {
    "version": 1,
    "invocation": "stdin",
    "command_field": None,
    "action_field": None,
    "schema": {
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "demo": {"type": "boolean"},
        },
        "additionalProperties": False,
    },
}
CLI_CONTRACT = {
    "version": 1,
    "invocation": "argv",
    "command_field": None,
    "action_field": None,
    "schema": {
        "type": "object",
        "properties": {
            "company-id": {"type": "string"},
            "start": {"type": "string"},
            "notify-no-event": {"type": "boolean"},
        },
        "additionalProperties": False,
    },
}


def _skill_md_with_body(body: str) -> str:
    """同 `SKILL_MD` 的 frontmatter，正文换成调用方给的 `body`（用于构造超大 SKILL.md）。"""
    return (
        "---\nname: demo-skill\ndescription: demo skill for runtime tests\n"
        "execution: sync\nplatform_label: Demo\n---\n\n" + body + "\n"
    )


def _skill_md_with_contract(contract: Mapping[str, Any]) -> str:
    frontmatter = yaml.safe_dump(
        {
            "name": "demo-skill",
            "description": "demo skill for runtime tests",
            "execution": "sync",
            "platform_label": "Demo",
            "invocation_contract": dict(contract),
        },
        sort_keys=False,
    )
    return f"---\n{frontmatter}---\n\n# Demo Skill\n\nRun scripts/main.py when the user asks.\n"


@dataclass(frozen=True)
class SkillEnv:
    registry: ToolRegistry
    skill: ResolvedSkill
    cache: SkillArtifactCache


def _zip_bytes(files: Mapping[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _env_for(
    tmp_path: Path,
    files: Mapping[str, str | bytes],
    *,
    execution_mode: str = "SYNC",
    contract: dict[str, Any] | None = None,
    entrypoint: str | None = None,
) -> SkillEnv:
    if contract is not None:
        files = {**files, "SKILL.md": _skill_md_with_contract(contract)}
    data = _zip_bytes(files)
    artifact_root = tmp_path / "artifacts"
    artifact_path = artifact_root / STORAGE_KEY
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_bytes(data)
    skill = ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key=SKILL_KEY,
        name="Demo Skill",
        description="demo skill for runtime tests",
        version="1.0.0",
        checksum="sha256:" + hashlib.sha256(data).hexdigest(),
        storage_key=STORAGE_KEY,
        execution_mode=execution_mode,
        frontmatter=(
            ({"invocation_contract": contract} if contract is not None else {})
            | ({"entrypoint": entrypoint} if entrypoint else {})
        ),
        source="ADMIN",
        risk_level="normal",
    )
    cache = SkillArtifactCache(NfsArtifactStore(artifact_root), tmp_path / "cache")
    registry = build_skill_registry(
        cache=cache,
        skills=(skill,),
        policy=AgentPolicy(deadline_ms=30_000),
        executor=_dev_executor(),
        workspace_dir=tmp_path / "workspace",
        execution_id=f"exec-{uuid.uuid4()}",
    )
    return SkillEnv(registry=registry, skill=skill, cache=cache)


@pytest.fixture
def skill_env(tmp_path: Path) -> SkillEnv:
    """**平铺**包：`SKILL.md` 直接在 zip 根（`cd <包目录> && zip -r x.zip .` 的产物）。"""
    return _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "scripts/main.py": MAIN_SCRIPT,
            "scripts/other.py": OTHER_SCRIPT,
            "references/guide.md": "guide body",
            "assets/overview.txt": "asset body",
            "references/big.txt": ("x" * 1000 + "\n") * 300,
        },
        contract=STDIN_CONTRACT,
    )


async def _call(
    registry: ToolRegistry,
    name: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    if name == EXECUTE_SKILL_TOOL:
        arguments = {k: v for k, v in arguments.items() if k != "path"}
        arguments = {"target": "skill", **arguments}
        name = "execute"
    definition = registry.get(name)
    assert definition.handler is not None
    call = ToolCall(call_id=f"call-{uuid.uuid4()}", name=name, arguments=arguments)
    try:
        result = await definition.handler(arguments, call=call)
    except ToolError as exc:
        return json.loads(exc.content())
    return json.loads(result.content)


def _error_code(payload: Mapping[str, Any]) -> str:
    error = payload["error"]
    assert isinstance(error, Mapping)
    code = error["code"]
    assert isinstance(code, str)
    return code


async def test_load_skill_returns_manifest_and_instructions(skill_env: SkillEnv) -> None:
    payload = await _call(skill_env.registry, LOAD_SKILL_TOOL, {"skill_key": SKILL_KEY})

    assert payload["manifest"] == {
        "name": SKILL_KEY,
        "description": "demo skill for runtime tests",
        "execution": "SYNC",
        "platform_label": "Demo",
        "entrypoint": "scripts/main.py",
        "invocation_contract": STDIN_CONTRACT,
    }
    assert payload["instructions"].startswith("# Demo Skill")
    assert "Run scripts/main.py" in payload["instructions"]
    assert "name: demo-skill" not in payload["instructions"]
    assert {item["path"] for item in payload["resources"]} == {
        "scripts/main.py",
        "scripts/other.py",
        "references/guide.md",
        "references/big.txt",
        "assets/overview.txt",
    }
    by_path = {item["path"]: item for item in payload["resources"]}
    assert by_path["references/guide.md"]["preview"] == "guide body"
    assert by_path["assets/overview.txt"]["kind"] == "asset"
    # 脚本与配置只给 path/size/kind，不生成预览，避免把技能说明撑大
    assert by_path["scripts/main.py"]["kind"] == "script"
    assert by_path["scripts/main.py"]["size"] > 0
    assert "preview" not in by_path["scripts/main.py"]


async def test_load_skill_full_body_survives_tool_result_wrapper(tmp_path: Path) -> None:
    """[回归 2026-10-01] 超过 8KB 的 SKILL.md 正文必须**整段**到达模型。

    `load_skill` 的返回就是要给模型读的正文，属「内容投递」；被大结果外置规则换成
    `{"artifact": {...}}` 加预览，等于把工具废掉。本条同时钉住**接线**：`build_skill_registry`
    产出的真实定义必须带 `externalizable_result=False` —— 只测 executor 的判定分支是不够的，
    漏了标记照样静默外置。
    """
    body = "# Demo Skill\n\n" + "正文放 SKILL.md，大段规范放 references。\n" * 400 + "END-OF-INSTRUCTIONS"
    env = _env_for(tmp_path, {"SKILL.md": _skill_md_with_body(body)})
    definition = env.registry.get(LOAD_SKILL_TOOL)
    assert definition.externalizable_result is False
    # 脚本输出是顺带数据，仍应保持可外置（默认 True）——标记只给内容投递类工具
    assert env.registry.get("execute").externalizable_result is True
    handler = definition.handler
    assert handler is not None

    raw = await handler(
        {"skill_key": SKILL_KEY},
        call=ToolCall(call_id="call-skill-1", name=LOAD_SKILL_TOOL),
    )
    assert len(raw.content.encode("utf-8")) > TOOL_RESULT_ARTIFACT_BYTES  # 前置条件：确实超过外置阈值

    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=f"skill-{uuid.uuid4()}",
            run_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
        ),
        audit_writer=None,
        artifact_writer=ArtifactResultWriter(tmp_path / "artifacts"),
    )
    result = await recorder(
        definition,
        {"skill_key": SKILL_KEY},
        handler=handler,
        call=ToolCall(call_id="call-skill-1", name=definition.name),
    )
    content = result.content

    assert "artifact" not in content
    payload = json.loads(content)
    assert payload["manifest"]["name"] == SKILL_KEY
    assert payload["instructions"] == body


async def test_wrapped_package_loads_from_runtime_cache(tmp_path: Path) -> None:
    """带一层包装目录的包（`zip -r x.zip <folder>`）必须能加载，且资源按**包根**解析。

    回归（2026-10-01 实测事故）：缓存把 zip **原样解包**，而运行时按「平坦根」找
    `SKILL.md` ⇒ 包装层的包在导入校验侧能过（校验侧有定位逻辑）、运行时却报
    `SKILL_PACKAGE_INVALID: missing SKILL.md`（用户侧表现：技能导入成功但 `load_skill` 加载不了）。
    夹具默认打**平铺**包，故这条路径此前无覆盖 —— 而「zip 一个文件夹」正是最自然的打包方式
    （也是 macOS Finder 压缩的形状）。定位规则现已收敛到 `muad_skill_sdk.locate_package_root`
    单点实现，两侧共用。
    """
    env = _env_for(
        tmp_path,
        {
            "demo-skill/SKILL.md": SKILL_MD,
            "demo-skill/scripts/main.py": MAIN_SCRIPT,
            "demo-skill/references/guide.md": "guide body",
        },
    )

    payload = await _call(env.registry, LOAD_SKILL_TOOL, {"skill_key": SKILL_KEY})
    assert payload["manifest"]["name"] == "demo-skill"
    assert payload["instructions"].startswith("# Demo Skill")

    guide = await _call(
        env.registry,
        READ_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "references/guide.md"},
    )
    assert guide["path"] == "references/guide.md"
    assert guide["content"] == "guide body"
    assert guide["truncated"] is False


async def test_read_skill_resource_reads_references_and_assets(skill_env: SkillEnv) -> None:
    guide = await _call(
        skill_env.registry,
        READ_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "references/guide.md"},
    )
    asset = await _call(
        skill_env.registry,
        READ_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "assets/overview.txt"},
    )

    assert guide["path"] == "references/guide.md" and guide["content"] == "guide body"
    assert asset["path"] == "assets/overview.txt" and asset["content"] == "asset body"


async def test_read_skill_resource_rejects_binary_instead_of_replacing_bytes(
    tmp_path: Path,
) -> None:
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "assets/logo.png": bytes(range(256)),
        },
    )

    payload = await _call(
        env.registry,
        READ_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "assets/logo.png"},
    )

    assert _error_code(payload) == "SKILL_RESOURCE_NOT_TEXT"
    assert "copy the package" in payload["error"]["message"]


async def test_read_skill_resource_rejects_traversal(skill_env: SkillEnv) -> None:
    for path in ("../escape.txt", "references/../../escape.txt", "/etc/passwd"):
        payload = await _call(
            skill_env.registry,
            READ_SKILL_RESOURCE_TOOL,
            {"skill_key": SKILL_KEY, "path": path},
        )
        assert _error_code(payload) == "COMMON_VALIDATION_ERROR"


async def test_search_skill_resource_returns_literal_hits(skill_env: SkillEnv) -> None:
    payload = await _call(
        skill_env.registry,
        SEARCH_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "references/guide.md", "query": "guide"},
    )

    assert payload["query"] == "guide"
    assert payload["hits"][0]["line"] == 1
    assert payload["hits"][0]["text"] == "guide body"
    assert payload["truncated"] is False


async def test_search_skill_resource_rejects_context_lines_over_max(
    skill_env: SkillEnv,
) -> None:
    payload = await _call(
        skill_env.registry,
        SEARCH_SKILL_RESOURCE_TOOL,
        {
            "skill_key": SKILL_KEY,
            "path": "references/guide.md",
            "query": "guide",
            "context_lines": MAX_CONTEXT_LINES + 1,
        },
    )

    assert _error_code(payload) == "COMMON_VALIDATION_ERROR"


async def test_read_skill_resource_default_page_fits_small_file(tmp_path: Path) -> None:
    """281 行小文件按默认分页应一次返回，不因旧的 200 行默认产生续页。"""
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "references/small.txt": "".join(f"line-{index}\n" for index in range(281)),
        },
    )
    payload = await _call(
        env.registry,
        READ_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "references/small.txt"},
    )
    assert payload["total_lines"] == 281
    assert payload["truncated"] is False
    assert payload["next_offset_line"] == 281
    assert payload["content"].count("\n") == 281


async def test_read_skill_resource_caps_page_by_bytes(skill_env: SkillEnv) -> None:
    """单页同时受行数与字节上限约束：长行走不满 200 行也必须截断。"""
    payload = await _call(
        skill_env.registry,
        READ_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": "references/big.txt"},
    )

    content = payload["content"]
    line_bytes = 1001  # fixture: "x" * 1000 + "\n"
    expected_lines = RESOURCE_PAGE_BYTES // line_bytes
    assert isinstance(content, str)
    assert payload["total_lines"] == 300
    assert payload["truncated"] is True
    assert payload["next_offset_line"] == expected_lines
    assert content.count("\n") == expected_lines

    collected = content
    offset = payload["next_offset_line"]
    while True:
        page = await _call(
            skill_env.registry,
            READ_SKILL_RESOURCE_TOOL,
            {
                "skill_key": SKILL_KEY,
                "path": "references/big.txt",
                "offset_line": offset,
                "limit_lines": RESOURCE_PAGE_LINES,
            },
        )
        collected += page["content"]
        if not page["truncated"]:
            break
        offset = page["next_offset_line"]
    assert collected == ("x" * 1000 + "\n") * 300


async def test_oversized_skill_instructions_link_to_complete_resource(tmp_path: Path) -> None:
    body = "# Demo Skill\n\n" + "操作说明\n" * 5_000 + "END-OF-INSTRUCTIONS"
    env = _env_for(tmp_path, {"SKILL.md": _skill_md_with_body(body)})
    preview = await _call(env.registry, LOAD_SKILL_TOOL, {"skill_key": SKILL_KEY})
    assert preview["instructions_truncated"] is True
    content = ""
    offset = 0
    while True:
        page = await _call(
            env.registry,
            READ_SKILL_RESOURCE_TOOL,
            {
                "skill_key": SKILL_KEY,
                "path": "SKILL.md",
                "offset_line": offset,
                "limit_lines": RESOURCE_PAGE_LINES,
            },
        )
        content += page["content"]
        if not page["truncated"]:
            break
        offset = page["next_offset_line"]
    assert content.rstrip().endswith("END-OF-INSTRUCTIONS")


async def test_execute_skill_runs_entry_script(skill_env: SkillEnv) -> None:
    payload = await _call(
        skill_env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "input": {"question": "hi"}},
    )

    assert payload["status"] == "SUCCEEDED"
    assert payload["exit_code"] == 0
    assert payload["result"] == {"echo": {"question": "hi"}, "script": "main"}


async def test_runtime_rejects_node_without_isolation(tmp_path: Path) -> None:
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "muad.skill.json": json.dumps({"runtime": "script", "entrypoint": "scripts/run.mjs"}),
            "scripts/run.mjs": 'console.log(JSON.stringify({message: "你好，见到你很高兴"}));',
        },
        contract=STDIN_CONTRACT,
    )
    arguments = {"skill_key": SKILL_KEY}
    payload = await _call(env.registry, EXECUTE_SKILL_TOOL, arguments)
    assert payload["error"]["code"] == "SKILL_EXECUTION_FAILED"
    assert "isolated sandbox" in payload["error"]["message"]


async def test_execute_skill_parses_indented_multi_line_result(tmp_path: Path) -> None:
    """端到端：脚本用 indent=2 打印结果，工具层仍应拿到结构化 result。"""
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "scripts/main.py": (
                "import json\n"
                "print(json.dumps({'ok': True, 'created': 2}, ensure_ascii=False, indent=2))\n"
            ),
        },
        contract=STDIN_CONTRACT,
    )

    payload = await _call(env.registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY})

    assert payload["status"] == "SUCCEEDED", payload
    assert payload["result"] == {"ok": True, "created": 2}


async def test_frozen_entrypoint_overrides_package_default(tmp_path: Path) -> None:
    env = _env_for(tmp_path, {
        "scripts/main.py": "raise RuntimeError('wrong script')",
        "scripts/report.py": 'import json; print(json.dumps(dict(selected=True)))',
    }, contract=CLI_CONTRACT, entrypoint="scripts/report.py")
    loaded = await _call(env.registry, LOAD_SKILL_TOOL, {"skill_key": SKILL_KEY})
    assert loaded["manifest"]["entrypoint"] == "scripts/report.py"
    payload = await _call(env.registry, EXECUTE_SKILL_TOOL, {
        "skill_key": SKILL_KEY, "argv": ["--company-id", "1"],
    })
    assert payload["result"] == {"selected": True}


@pytest.mark.parametrize("entrypoint", ["scripts/missing.js", "../main.py", "/main.py"])
async def test_invalid_frozen_entrypoint_never_falls_back(tmp_path: Path, entrypoint: str) -> None:
    env = _env_for(
        tmp_path, {"scripts/main.py": "print(123)"}, contract=STDIN_CONTRACT, entrypoint=entrypoint,
    )
    payload = await _call(env.registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY})
    assert payload["error"]["code"] == "SKILL_EXECUTION_FAILED"
    assert payload["error"]["retryable"] is False


async def test_execute_skill_passes_cli_args_without_shell(tmp_path: Path) -> None:
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "scripts/main.py": "import json, sys\nprint(json.dumps({'argv': sys.argv[1:]}))\n",
        },
        contract=CLI_CONTRACT,
    )

    payload = await _call(
        env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "argv": ["--company-id", "a b; echo not-executed"]},
    )

    assert payload["status"] == "SUCCEEDED"
    assert payload["result"] == {"argv": ["--company-id", "a b; echo not-executed"]}



@pytest.mark.parametrize(
    "argv",
    ["--company-id", [1], ["bad\x00arg"], None],
)
async def test_skill_tools_reject_invalid_argv(
    skill_env: SkillEnv, argv: Any
) -> None:
    arguments: dict[str, Any] = {"skill_key": SKILL_KEY}
    if argv is not None:
        arguments["argv"] = argv

    payload = await _call(skill_env.registry, EXECUTE_SKILL_TOOL, arguments)
    if argv is None:
        assert payload["status"] == "SUCCEEDED"
    else:
        assert _error_code(payload) == "COMMON_VALIDATION_ERROR"


async def test_execute_skill_guard_rejects_input_only_for_argv_contract(
    tmp_path: Path,
) -> None:
    env = _env_for(
        tmp_path,
        {"SKILL.md": SKILL_MD, "scripts/main.py": MAIN_SCRIPT},
        contract=ARGV_CONTRACT,
    )

    payload = await _call(
        env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "input": {"company_id": "1"}},
    )

    assert _error_code(payload) == "SKILL_INVOCATION_INVALID"
    error = payload["error"]
    assert error["retryable"] is True
    assert error["detail"]["reason"] == "CHANNEL_MISMATCH"
    assert error["detail"]["field"] == "payload.input"


async def test_execute_skill_guard_accepts_declared_argv(tmp_path: Path) -> None:
    env = _env_for(
        tmp_path,
        {"SKILL.md": SKILL_MD, "scripts/main.py": MAIN_SCRIPT},
        contract=ARGV_CONTRACT,
    )

    payload = await _call(
        env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "argv": ["--company-id", "1"]},
    )

    assert payload["status"] == "SUCCEEDED"


async def test_execute_skill_guard_accepts_integer_argv(tmp_path: Path) -> None:
    env = _env_for(
        tmp_path,
        {"SKILL.md": SKILL_MD, "scripts/main.py": MAIN_SCRIPT},
        contract=ARGV_CONTRACT,
    )

    payload = await _call(
        env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "argv": ["--company-id", "1", "--days", "30"]},
    )

    assert payload["status"] == "SUCCEEDED"


async def test_load_skill_manifest_exposes_entrypoint_and_contract(tmp_path: Path) -> None:
    env = _env_for(
        tmp_path,
        {"SKILL.md": SKILL_MD, "scripts/main.py": MAIN_SCRIPT},
        contract=ARGV_CONTRACT,
    )

    payload = await _call(env.registry, LOAD_SKILL_TOOL, {"skill_key": SKILL_KEY})

    assert payload["manifest"]["entrypoint"] == "scripts/main.py"
    assert payload["manifest"]["invocation_contract"] == ARGV_CONTRACT


def test_skill_tool_schemas_expose_bounded_argv(skill_env: SkillEnv) -> None:
    for tool in ("execute",):
        properties = skill_env.registry.get(tool).input_schema["properties"]
        assert properties["argv"]["type"] == "array"
        assert properties["argv"]["items"] == {"type": "string"}
        assert properties["argv"]["maxItems"] == MAX_SKILL_ARGV_ITEMS
        assert "script" not in properties
        assert properties["target"]["enum"] == ["skill"]


async def test_execute_rejects_removed_script_parameter(skill_env: SkillEnv) -> None:
    payload = await _call(
        skill_env.registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY, "script": "main.py"},
    )
    assert _error_code(payload) == "COMMON_VALIDATION_ERROR"
    assert "cannot use script" in payload["error"]["message"]


@pytest.mark.parametrize(
    "tool_name",
    (LOAD_SKILL_TOOL, READ_SKILL_RESOURCE_TOOL, EXECUTE_SKILL_TOOL),
)
async def test_unknown_skill_is_a_tool_error(skill_env: SkillEnv, tool_name: str) -> None:
    payload = await _call(
        skill_env.registry,
        tool_name,
        {"skill_key": "not-effective", "path": "references/guide.md"},
    )

    assert _error_code(payload) == "SKILL_NOT_EFFECTIVE"


async def test_unsupported_parameter_names_the_keys_and_the_target(skill_env: SkillEnv) -> None:
    """跨 target 的键（例如 workspace 的 command）必须显式拒绝，并把键名回给模型。"""
    definition = skill_env.registry.get("execute")
    assert definition.handler is not None

    call = ToolCall(
        call_id="call-unsupported",
        name="execute",
        arguments={"target": "skill", "skill_key": SKILL_KEY, "command": "echo hi"},
    )
    with pytest.raises(ToolError) as caught:
        await definition.handler(call.arguments, call=call)

    error = json.loads(caught.value.content())["error"]
    assert error["code"] == "COMMON_VALIDATION_ERROR"
    assert error["message"].startswith("parameters do not match execution target")
    assert "target=skill cannot use command" in error["message"]
    assert "skill_key" in error["message"], "允许的键也要一并给出，模型才知道该怎么改"


async def test_execute_skill_accepts_call_timeout(tmp_path: Path) -> None:
    """`timeout_sec` 与 target=workspace/draft 同义：SYNC Skill 也接受（只能收紧，不能放宽）。"""
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "scripts/main.py": "import json\nprint(json.dumps({'ok': True}))\n",
        },
        contract=STDIN_CONTRACT,
    )

    payload = await _call(
        env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "timeout_sec": 10},
    )

    assert payload.get("error") is None, "多带 timeout_sec 不该再被判成参数不匹配"
    assert payload["status"] == "SUCCEEDED"


async def test_execute_skill_honours_a_shorter_call_timeout(tmp_path: Path) -> None:
    env = _env_for(
        tmp_path,
        {
            "SKILL.md": SKILL_MD,
            "scripts/main.py": "import time\ntime.sleep(5)\n",
        },
        contract=STDIN_CONTRACT,
    )

    payload = await _call(
        env.registry,
        EXECUTE_SKILL_TOOL,
        {"skill_key": SKILL_KEY, "timeout_sec": 0.2},
    )

    assert payload.get("status") != "SUCCEEDED", "给了更短的超时就必须真的按它掐断"


async def test_execute_skill_rejects_an_invalid_call_timeout(skill_env: SkillEnv) -> None:
    payload = await _call(
        skill_env.registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY, "timeout_sec": 0}
    )

    assert _error_code(payload) == "COMMON_VALIDATION_ERROR"
    assert "timeout_sec must be a positive number" in payload["error"]["message"]


async def test_async_skill_rejects_call_timeout(tmp_path: Path) -> None:
    """ASYNC Skill 由 Task 的 deadline 管时间：多带 timeout_sec 要显式说清楚，不能静默忽略。"""
    env = _env_for(
        tmp_path,
        {"SKILL.md": SKILL_MD, "scripts/main.py": MAIN_SCRIPT},
        execution_mode="ASYNC",
        contract=STDIN_CONTRACT,
    )

    payload = await _call(
        env.registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY, "timeout_sec": 5}
    )

    assert _error_code(payload) == "COMMON_VALIDATION_ERROR"
    assert "async Skill does not accept timeout_sec" in payload["error"]["message"]


async def test_missing_artifact_surfaces_unavailable_code(skill_env: SkillEnv) -> None:
    missing = skill_env.skill.model_copy(update={"storage_key": "skills/demo-skill/missing.zip"})
    registry = build_skill_registry(
        cache=skill_env.cache,
        skills=(missing,),
        policy=AgentPolicy(deadline_ms=30_000),
    )

    payload = await _call(registry, LOAD_SKILL_TOOL, {"skill_key": SKILL_KEY})

    assert _error_code(payload) == "SKILL_ARTIFACT_UNAVAILABLE"


class ScriptedProvider:
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if len(self.requests) == 1:
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(
                    ModelToolCall(
                        id="call-1",
                        name="execute",
                        arguments={"target": "skill", "skill_key": SKILL_KEY, "input": {"question": "hi"}},
                    ),
                ),
            )
        return ModelResponse(content="final answer", finish_reason="stop")


async def _never_cancelled() -> bool:
    return False


def _executor_request(skill: ResolvedSkill) -> ExecutorRequest:
    return ExecutorRequest(
        agent=ResolvedAgent(
            id=uuid.uuid4(),
            key="demo-agent",
            revision=1,
            instructions="be helpful",
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://llm.test/v1",
        ),
        input_text="use the demo skill",
        is_cancel_requested=_never_cancelled,
        skills=(skill,),
    )


def _chat_registry(
    env: SkillEnv, monkeypatch: pytest.MonkeyPatch, action: DraftAction | None = None,
) -> tuple[ExecutorRequest, ToolRegistry]:
    from muad_agent_runtime.application import executor

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-internal-token")
    monkeypatch.setattr(executor, "get_session_factory", async_sessionmaker)
    context = ExecutorRunContext(
        "tenant", uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
        delivery_route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="user"),
        submission_id=uuid.uuid4(),
    )
    skill = env.skill.model_copy(update={"key": EXECUTION_EXPORT_SKILL_KEY})
    request = replace(
        _executor_request(skill),
        run_context=context,
        execution_identity=executor.ExecutionIdentity(context.tenant_id, context.run_id, "owner", 1),
        draft_action=DraftActionAuthorization(action, uuid.uuid4(), "hash", "ref", 1) if action else None,
    )
    registry = build_registry(
        request=request, cache=env.cache, audit_writer=None, mcp_adapter=None,
        task_client=Mock(spec=executor.WorkerTaskClient),
        export_client=Mock(spec=executor.ConsoleExecutionExportClient),
        delivery_client=Mock(spec=executor.GatewayDeliveryClient),
    )
    return request, registry


async def test_chat_provider_receives_ordered_tools_and_unchanged_request_bytes(
    skill_env: SkillEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.executor import _agent_runner, _ModelResources
    from muad_agent_runtime.application.model_call_trace import ModelCallTrace

    request, registry = _chat_registry(skill_env, monkeypatch)
    assert "ask_user" not in {tool.name for tool in registry.list()}
    bodies: list[bytes] = []

    def capture(post: httpx.Request) -> httpx.Response:
        bodies.append(post.content)
        choice = {"message": {"content": "ok"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
        provider = OpenAICompatibleProvider(
            base_url=request.model.base_url, model=request.model.model_id, api_key=None, client=client,
        )
        models = _ModelResources(provider, None, None, ModelCallTrace(audit_enabled=False), False)
        runner = _agent_runner(request, models, registry, None, None)
        executor = AgentRunnerExecutor(runner=runner, request=request)
        events = [event async for event in executor.run()]
    assert "".join(str(event.data.get("delta", "")) for event in events) == "ok"
    (body,) = bodies
    names = [tool["function"]["name"] for tool in json.loads(body)["tools"]]
    assert names == [tool.name for tool in registry.list()] == [
        "execute", "skill_draft", "search_skills", "load_skill", "read_skill_resource",
        "search_skill_resource", "read_attachment", "read_workspace_file",
        "save_attachment_to_workspace", "search_attachment",
        "list_attachments", "append_artifact", "deliver_artifact", "view_image", "write_artifact",
        "create_archive", "export_skill_package", "export_execution_record", "list_delivery_targets",
        "draft_schedule", "draft_schedule_update", "promote_run", "list_schedules", "get_schedule",
        "pause_schedule", "resume_schedule", "cancel_schedule", "delete_schedule", "get_task",
        "list_tasks", "cancel_task", "answer_task", "current_time", "recall", "forget", "remember",
        "ask_user",
    ]
    # 按原始 HTTP 请求体核对提示、示例、Schema 键序及空白，不对 JSON 排序或重编码。
    assert hashlib.sha256(body).hexdigest() == (
        "036da35226d308a5c6e8e13b6e6a35a3c6ba1fa5d47bab138d975b486dd2f019"
    )


def test_chat_tool_execution_contracts(skill_env: SkillEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    _, registry = _chat_registry(skill_env, monkeypatch)
    tools = registry.list()
    parallel = [tool for tool in tools if tool.concurrency is ToolConcurrency.PARALLEL_READ]
    assert [tool.name for tool in parallel] == [
        "search_skills", "read_skill_resource", "search_skill_resource",
        "list_schedules", "get_schedule", "get_task", "list_tasks",
    ]
    assert all(tool.effect is ToolEffect.READ and tool.resource_key is not None for tool in parallel)
    assert [tool.name for tool in tools if tool.retry_safety is ToolRetrySafety.IDEMPOTENT] == [
        "deliver_artifact", "export_skill_package", "export_execution_record",
    ]
    assert [tool.name for tool in tools if tool.write_operation_key is not None] == ["deliver_artifact"]
    assert [tool.name for tool in tools if not tool.externalizable_result] == [
        "search_skills", "load_skill", "read_skill_resource", "search_skill_resource",
        "read_attachment", "read_workspace_file", "search_attachment", "export_skill_package",
        "export_execution_record", "recall", "forget", "remember",
    ]
    assert registry.get("execute").capabilities == {
        ToolCapability.SKILL_EXECUTE, ToolCapability.WORKSPACE, ToolCapability.DRAFT,
    }


@pytest.mark.parametrize(("action", "bound"), [
    ("CONFIRM", "confirm_schedule_draft"),
    ("REJECT", "reject_schedule_draft"),
])
def test_chat_only_registers_the_authorized_draft_action(
    skill_env: SkillEnv, monkeypatch: pytest.MonkeyPatch, action: DraftAction, bound: str,
) -> None:
    _, registry = _chat_registry(skill_env, monkeypatch, action)
    names = [tool.name for tool in registry.list()]
    assert names[names.index("delete_schedule") + 1:names.index("get_task")] == [bound]
    assert set(names) & {"confirm_schedule_draft", "reject_schedule_draft"} == {bound}


async def test_full_run_executes_skill_tool_and_feeds_result_to_model(skill_env: SkillEnv) -> None:
    provider = ScriptedProvider()
    runner = AgentRunner(
        provider=provider,
        registry=skill_env.registry,
        hooks=HookPipeline(),
    )
    executor = AgentRunnerExecutor(runner=runner, request=_executor_request(skill_env.skill))

    events = [event async for event in executor.run()]

    final_text = "".join(str(event.data.get("delta", "")) for event in events)
    assert final_text == "final answer"
    assert len(provider.requests) == 2
    assert [tool.name for tool in provider.requests[0].tools] == [
        "execute",
        SEARCH_SKILLS_TOOL,
        LOAD_SKILL_TOOL,
        READ_SKILL_RESOURCE_TOOL,
        SEARCH_SKILL_RESOURCE_TOOL,
    ]
    tool_message = provider.requests[1].messages[-1]
    assert tool_message.role is ModelRole.TOOL
    assert tool_message.tool_call_id == "call-1"
    payload = json.loads(tool_message.content)
    assert payload["status"] == "SUCCEEDED"
    assert payload["result"] == {"echo": {"question": "hi"}, "script": "main"}


@pytest.mark.parametrize("tool_name", [LOAD_SKILL_TOOL, EXECUTE_TOOL])
async def test_misrouted_session_manager_can_use_workspace_in_same_run(
    skill_env: SkillEnv, monkeypatch: pytest.MonkeyPatch, tool_name: str,
) -> None:
    from muad_agent_runtime.application.executor import _agent_runner, _ModelResources
    from muad_agent_runtime.application.model_call_trace import ModelCallTrace

    from tests.agent_core.test_runner import ScriptedModelProvider, _text, _tool_call

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-internal-token")
    original = {"skill_key": "session-manager"}
    if tool_name == EXECUTE_TOOL:
        original["target"] = "skill"
    workspace = {"target": "workspace", "command": "session-manager list-platforms"}
    provider = ScriptedModelProvider([
        _tool_call("wrong", tool_name, original),
        _tool_call("corrected", EXECUTE_TOOL, workspace),
        _text("MSSP 会话可用"),
    ])
    executed: list[dict[str, Any]] = []

    async def execute(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        executed.append(dict(arguments))
        return ToolResult('{"platforms":[{"key":"mssp","available":true}]}')

    registry = ToolRegistry()
    registry.register(skill_env.registry.get(LOAD_SKILL_TOOL))
    registry.register(ToolDefinition(
        EXECUTE_TOOL, "Execute a workspace command", {"type": "object"}, ToolEffect.EXTERNAL,
        execute, capabilities=frozenset({ToolCapability.WORKSPACE}),
    ))
    request = replace(
        _executor_request(skill_env.skill), input_text="列一下我的平台 session",
        run_context=ExecutorRunContext("tenant", uuid.uuid4(), uuid.uuid4(), uuid.uuid4()),
    )
    models = _ModelResources(provider, None, None, ModelCallTrace(audit_enabled=False), False)
    runner = _agent_runner(request, models, registry, None, None)
    assert "ask_user" not in {tool.name for tool in registry.list()}
    result = await runner.run(AgentRunRequest(request.model.model_id, request.agent.instructions))
    assert result.status is AgentRunStatus.COMPLETED
    assert executed == [workspace]
    receipt = json.loads(provider.requests[1].messages[-1].content)
    assert _error_code(receipt) == "COMMON_VALIDATION_ERROR"
    assert 'target="workspace"' in receipt["error"]["message"]
    assert "session-manager list-platforms" in receipt["error"]["message"]
    assert '"available":true' in provider.requests[2].messages[-1].content


async def test_unified_execute_rejects_mixed_target_parameters(skill_env: SkillEnv) -> None:
    handler = skill_env.registry.get("execute").handler
    assert handler is not None
    for args in (
        {"target": "workspace", "command": "true", "skill_key": SKILL_KEY},
        {"target": "skill", "skill_key": SKILL_KEY, "command": "true"},
        {"target": "draft", "draft_id": "draft", "command": "true", "platforms": ["mssp"]},
    ):
        with pytest.raises(ToolError) as caught:
            await handler(
                args,
                call=ToolCall(call_id="mixed", name="execute", arguments=args),
            )
        assert caught.value.code == "COMMON_VALIDATION_ERROR"


def test_unified_skill_uses_frozen_authorization(skill_env: SkillEnv) -> None:
    from muad_agent_core.tools.pipeline import PreparedToolCall
    from muad_agent_runtime.application.executor import _frozen_tool_policy

    policy = _frozen_tool_policy(_executor_request(skill_env.skill))
    def decision(arguments: dict):
        return policy(PreparedToolCall("id", "execute", arguments, "hash"))

    assert decision({"target": "skill", "skill_key": SKILL_KEY}).allowed
    denied = decision({"target": "skill", "skill_key": "not-effective"})
    assert not denied.allowed
    assert denied.error_code == "SKILL_NOT_EFFECTIVE"
    assert "not-effective" in denied.reason
    unavailable = decision({"target": "skill", "skill_key": "session-manager"})
    assert unavailable.error_code == "SKILL_NOT_EFFECTIVE"
    with_workspace = _frozen_tool_policy(_executor_request(skill_env.skill), workspace_sessions=True)
    assert with_workspace(PreparedToolCall("id", "execute", {
        "target": "skill", "skill_key": "not-effective",
    }, "hash")).error_code == "SKILL_NOT_EFFECTIVE"
    assert not decision({"target": "skill", "skill_key": SKILL_KEY, "completion_mode": "JOIN"}).allowed
    assert decision({"target": "workspace", "command": "true"}).allowed


def _registry_with_keys(tmp_path: Path, *keys: str) -> ToolRegistry:
    """按给定 key 造一个技能工具集（检索不碰产物缓存，故不建 zip）。"""
    skills = tuple(
        ResolvedSkill(
            skill_id=uuid.uuid4(),
            artifact_id=uuid.uuid4(),
            key=key,
            name=f"Name {key}",
            description=f"description for {key}",
            version="1.0.0",
            checksum="sha256:" + "0" * 64,
            storage_key=f"skills/{key}/1.0.0/skill.zip",
            execution_mode="SYNC",
            source="ADMIN",
            risk_level="normal",
        )
        for key in keys
    )
    return build_skill_registry(
        cache=SkillArtifactCache(NfsArtifactStore(tmp_path / "artifacts"), tmp_path / "cache"),
        skills=skills,
        policy=AgentPolicy(deadline_ms=30_000),
    )


async def test_search_skills_returns_entries_the_model_can_act_on(tmp_path: Path) -> None:
    """返回的必须是**目录同一行格式**：模型据此拿到 key 就能 load_skill / execute_skill。"""
    registry = _registry_with_keys(tmp_path, "weather-query", "policy-check")

    payload = await _call(registry, SEARCH_SKILLS_TOOL, {"query": "policy"})

    assert payload["total_matches"] == 1
    assert payload["skills"] == ["- policy-check: Name policy-check - description for policy-check"]
    assert "truncated" not in payload


async def test_search_skills_requires_every_term(tmp_path: Path) -> None:
    """多词取 AND：取 OR 会让「weather policy」匹配一大片无关技能，把结果上限吃满。"""
    registry = _registry_with_keys(tmp_path, "weather-query", "policy-check")

    both = await _call(registry, SEARCH_SKILLS_TOOL, {"query": "WEATHER query"})
    assert both["total_matches"] == 1

    neither = await _call(registry, SEARCH_SKILLS_TOOL, {"query": "weather policy"})
    assert neither["total_matches"] == 0
    assert neither["skills"] == []


async def test_search_skills_bounds_its_own_result(tmp_path: Path) -> None:
    """结果同目录预算收口：否则技能一多，"检索"只是把上下文膨胀从提示词搬进工具结果。"""
    registry = _registry_with_keys(
        tmp_path, *(f"skill-{index:03d}" for index in range(MAX_CATALOG_ENTRIES + 3))
    )

    payload = await _call(registry, SEARCH_SKILLS_TOOL, {"query": "skill"})

    assert payload["total_matches"] == MAX_CATALOG_ENTRIES + 3
    assert len(payload["skills"]) == MAX_CATALOG_ENTRIES
    assert payload["truncated"] is True


async def test_search_skills_without_a_query_lists_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """问「我有哪些技能」时模型没有关键词：省略/空 query 就是列全部，不是校验失败。"""
    registry = _registry_with_keys(tmp_path, "weather-query", "policy-check")

    def unexpected_match(*_args: object) -> bool:
        pytest.fail("Empty search should reuse the full catalog")

    monkeypatch.setattr("muad_agent_runtime.application.skill_tools._matches", unexpected_match)
    omitted = await _call(registry, SEARCH_SKILLS_TOOL, {})
    blank = await _call(registry, SEARCH_SKILLS_TOOL, {"query": " \t\u3000 "})

    expected = [
        "- weather-query: Name weather-query - description for weather-query",
        "- policy-check: Name policy-check - description for policy-check",
    ]
    assert omitted["total_matches"] == 2
    assert omitted["skills"] == expected
    assert blank == omitted


async def test_search_skills_validation_error_is_returned_as_correctable(tmp_path: Path) -> None:
    """非字符串 query 必须**返回**错误体：抛出去的 SkillToolError 会被判成确定性失败、首轮即停。"""
    definition = _registry_with_keys(tmp_path, "policy-check").get(SEARCH_SKILLS_TOOL)
    assert definition.handler is not None

    call = ToolCall(call_id="call-invalid-query", name=SEARCH_SKILLS_TOOL)
    with pytest.raises(ToolError) as caught:
        await definition.handler({"query": 1}, call=call)

    assert caught.value.code == "COMMON_VALIDATION_ERROR"
    assert caught.value.outcome().failure_layer is FailureLayer.TOOL
    assert caught.value.outcome().retryable is True


def test_search_skills_is_content_delivery_over_a_strict_schema(tmp_path: Path) -> None:
    """内容投递（不得被大结果外置换成预览）＋ 严格入参（多一个字段整体拒绝；query 可省略）。"""
    definition = _registry_with_keys(tmp_path, "policy-check").get(SEARCH_SKILLS_TOOL)

    assert definition.effect is ToolEffect.READ
    assert definition.externalizable_result is False
    assert definition.input_schema["additionalProperties"] is False
    assert definition.input_schema["required"] == []


def test_skill_tools_are_not_registered_without_effective_skills(tmp_path: Path) -> None:
    """一个生效技能都没有时，这几个工具**全都无从调用**（key 从哪来？），目录段也是空的。

    注册它们只会让模型猜一个 key、白跑一轮换回 `SKILL_NOT_EFFECTIVE`。
    """
    registry = _registry_with_keys(tmp_path)

    assert registry.list() == ()


def test_skill_only_execute_description_guides_scripts_without_advertising_workspace(tmp_path: Path) -> None:
    definition = _registry_with_keys(tmp_path, "policy-check").get(EXECUTE_TOOL)
    description = definition.description

    assert "A skill's scripts can use session-manager get-state for platforms in its manifest" in description
    assert "target=workspace" not in description
    assert "fail-closed" in description
    assert "do not ask for another confirmation" in description
    assert "summarize resolved arguments" in description and "confirmation via ask_user" in description
    assert "keep the receipt" in description and "Do not output credentials" in description
    assert "exits successfully" in description and "avoid repeating the failed call unchanged" in description


class _StartFailedExecutor:
    """沙箱前置启动失败：命令没有进入执行阶段。"""

    async def execute(self, request: Any) -> Any:
        return SkillExecutionResult(
            status=SkillExecutionStatus.FAILED,
            stderr="bwrap: Can't fork for pid 1: Resource temporarily unavailable",
            exit_code=1,
            duration_ms=1,
            output_notice="SANDBOX_START_FAILED",
            execution_started=False,
        )


class _RejectingExecutor:
    """平台取登录态失败：执行器带 detail 抛出（与真实适配器同形状）。"""

    def __init__(self, *, retryable: bool = False) -> None:
        self._retryable = retryable

    async def execute(self, request: Any) -> Any:
        raise SkillExecutionError(
            "PLATFORM_AUTH_REJECTED",
            code="PLATFORM_AUTH_REJECTED",
            detail={"http_status": 200, "business_code": 9348, "message": "签名校验失败"},
            retryable=self._retryable,
            platform_sessions={
                "platforms": [
                    {"key": "mssp", "available": True, "expiresAt": "2026-11-20T10:00:00+00:00"},
                    {
                        "key": "mssw",
                        "available": False,
                        "error": {"code": "PLATFORM_AUTH_REJECTED"},
                    },
                ]
            },
        )


async def test_execute_skill_surfaces_the_platform_reason(
    skill_env: SkillEnv, tmp_path: Path
) -> None:
    """平台非正常响应：工具结果带上 detail（模型据此告诉用户平台侧原因）。"""
    registry = build_skill_registry(
        cache=skill_env.cache,
        skills=(skill_env.skill,),
        policy=AgentPolicy(deadline_ms=30_000),
        executor=_RejectingExecutor(),
        workspace_dir=tmp_path / "workspace",
        execution_id=f"exec-{uuid.uuid4()}",
    )

    payload = await _call(
        registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY, "input": {"demo": True}}
    )

    assert payload["error"]["code"] == "SKILL_EXECUTION_FAILED"
    assert payload["error"]["message"] == "PLATFORM_AUTH_REJECTED"
    assert payload["error"]["detail"] == {
        "http_status": 200,
        "business_code": 9348,
        "message": "签名校验失败",
    }
    assert payload["platform_sessions"]["platforms"][0]["available"] is True
    assert payload["platform_sessions"]["platforms"][1]["available"] is False


async def test_execute_skill_start_failure_is_marked_retryable(
    skill_env: SkillEnv, tmp_path: Path
) -> None:
    """确认未启动：模型拿到原始错误和 retryable=true，自己决定是否重试。"""
    registry = build_skill_registry(
        cache=skill_env.cache,
        skills=(skill_env.skill,),
        policy=AgentPolicy(deadline_ms=30_000),
        executor=_StartFailedExecutor(),
        workspace_dir=tmp_path / "workspace",
        execution_id=f"exec-{uuid.uuid4()}",
    )

    payload = await _call(
        registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY, "input": {"demo": True}}
    )

    assert payload["output_notice"] == "SANDBOX_START_FAILED"
    assert "Can't fork for pid 1" in payload["stderr"]
    assert payload["error"]["retryable"] is True
    assert payload["error"]["code"] == "SKILL_EXECUTION_FAILED"


async def test_retryable_skill_failure_carries_the_flag(skill_env: SkillEnv, tmp_path: Path) -> None:
    """可重试失败（网络/超时类）必须在工具结果里标注，Runner 才允许按阈值再试。"""
    registry = build_skill_registry(
        cache=skill_env.cache,
        skills=(skill_env.skill,),
        policy=AgentPolicy(deadline_ms=30_000),
        executor=_RejectingExecutor(retryable=True),
        workspace_dir=tmp_path / "workspace",
        execution_id=f"exec-{uuid.uuid4()}",
    )

    payload = await _call(
        registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY, "input": {"demo": True}}
    )

    assert payload["error"]["retryable"] is True


@pytest.mark.unit
async def test_chat_skill_projects_only_registered_outputs_on_confirmed_window_limit(skill_env, tmp_path):
    from unittest.mock import AsyncMock

    from muad_agent_core.skill import OutputFile, SkillExecutionResult, SkillExecutionStatus
    from muad_agent_core.tools import ArtifactRole
    from muad_agent_core.tools.outcome import BusinessStatus

    saved = tmp_path / "partial.json"
    saved.write_text('{"available": true}')
    partial = OutputFile(relative_path=saved.name, path=saved, size=saved.stat().st_size, checksum="checksum")
    rejected = OutputFile(relative_path="rejected.json", path=saved, size=0, checksum="rejected")
    executor = AsyncMock()
    executor.execute.return_value = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED, exit_code=79, stderr="internal diagnostic",
        outputs=(partial, rejected), platform_window_limited=True,
    )
    output_id = str(uuid.uuid4())
    registrar = AsyncMock()
    registrar.register.side_effect = [output_id, OSError("could not register output")]
    registry = build_skill_registry(
        cache=skill_env.cache, skills=(skill_env.skill,), policy=AgentPolicy(),
        executor=executor, output_registrar=registrar,
    )
    handler = registry.get(EXECUTE_TOOL).handler
    arguments = {"target": "skill", "skill_key": SKILL_KEY, "input": {"question": "hi"}}
    call = ToolCall(call_id="window-limited", name=EXECUTE_TOOL, model_name=EXECUTE_TOOL, arguments=arguments)

    result = await handler(arguments, call=call)

    assert result.outcome.business_status is BusinessStatus.RATE_LIMITED
    assert json.loads(result.content) == {
        "status": "RATE_LIMITED", "error_code": "LOCAL_RATE_LIMITED", "output_artifact_ids": [output_id],
    }
    assert [(item.artifact_id, item.role) for item in result.artifacts] == [
        (output_id, ArtifactRole.ATTACHMENT),
    ]


@pytest.mark.unit
async def test_failed_skill_without_failure_envelope_reports_the_contract_violation(
    skill_env: SkillEnv, tmp_path: Path,
) -> None:
    """技能非零退出却没写信封：模型必须看到「结果不可核对」，而不是一句自然语言。"""
    from unittest.mock import AsyncMock

    from muad_agent_core.skill import SkillExecutionResult, SkillExecutionStatus

    executor = AsyncMock()
    executor.execute.return_value = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        exit_code=1,
        stderr="执行失败: 客户查询接口返回 HTTP 401\n",
    )
    registry = build_skill_registry(
        cache=skill_env.cache, skills=(skill_env.skill,), policy=AgentPolicy(deadline_ms=30_000),
        executor=executor, workspace_dir=tmp_path / "workspace",
    )
    handler = registry.get(EXECUTE_TOOL).handler
    arguments = {"target": "skill", "skill_key": SKILL_KEY, "input": {"question": "hi"}}
    call = ToolCall(
        call_id="missing-envelope", name=EXECUTE_TOOL, model_name=EXECUTE_TOOL, arguments=arguments,
    )

    result = await handler(arguments, call=call)

    payload = json.loads(result.content)
    assert payload["error"] == {
        "code": "SKILL_OUTPUT_CONTRACT_VIOLATION",
        "message": (
            "Skill exited non-zero without a failure envelope "
            "(code/message/retryable) as the last stderr line; "
            "the result cannot be verified."
        ),
        "retryable": False,
    }
    assert "HTTP 401" in payload["stderr"]
    assert result.outcome.control.outcome_known is False


@pytest.mark.unit
async def test_failed_skill_with_envelope_projects_the_business_error(
    skill_env: SkillEnv, tmp_path: Path,
) -> None:
    """有信封时回传业务错误码与可重试性，模型据此决定换参数还是告知用户。"""
    from unittest.mock import AsyncMock

    from muad_agent_core.skill import SkillExecutionResult, SkillExecutionStatus

    executor = AsyncMock()
    executor.execute.return_value = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        exit_code=1,
        stderr=json.dumps(
            {
                "ok": False,
                "error": {
                    "code": "MSSW_HTTP_401",
                    "message": "客户查询接口返回 HTTP 401",
                    "retryable": False,
                },
            },
            ensure_ascii=False,
        ),
    )
    registry = build_skill_registry(
        cache=skill_env.cache, skills=(skill_env.skill,), policy=AgentPolicy(deadline_ms=30_000),
        executor=executor, workspace_dir=tmp_path / "workspace",
    )
    handler = registry.get(EXECUTE_TOOL).handler
    arguments = {"target": "skill", "skill_key": SKILL_KEY, "input": {"question": "hi"}}
    call = ToolCall(call_id="envelope", name=EXECUTE_TOOL, model_name=EXECUTE_TOOL, arguments=arguments)

    result = await handler(arguments, call=call)

    payload = json.loads(result.content)
    assert payload["error"] == {
        "code": "MSSW_HTTP_401",
        "message": "客户查询接口返回 HTTP 401",
        "retryable": False,
    }
    assert result.outcome.control.outcome_known is True


@pytest.mark.parametrize(("draft_key", "conclusion", "exit_code"), [
    ("violating-skill", "FAILED", 1),
    ("compliant-skill", "SUCCEEDED", 0),
])
async def test_sync_review_binds_authorized_draft_revision_to_real_findings(
    tmp_path: Path, draft_key: str, conclusion: str, exit_code: int,
) -> None:
    from muad_agent_core.skill.draft_shell import DraftShellArchive
    from muad_agent_runtime.application.skill_tools import SkillToolSet

    repository = Path(__file__).resolve().parents[2]
    review_dir = repository / "skills/self-skill-review"
    target_dir = repository / "tests/skills/self_skill_review/fixtures" / draft_key
    draft_id = str(uuid.uuid4())
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        for file in target_dir.rglob("*"):
            if file.is_file():
                package.write(file, file.relative_to(target_dir))
    keys: list[str] = []

    class DraftLoader:
        async def review_archive(self, key: str) -> DraftShellArchive:
            keys.append(key)
            return DraftShellArchive(draft_id, 9, archive.getvalue(), str(uuid.uuid4()))

    checksum = "sha256:" + "a" * 64
    skill = ResolvedSkill(
        skill_id=uuid.uuid4(), artifact_id=uuid.uuid4(), key="self-skill-review",
        name="self-skill-review", description="review", version="1.0.0", checksum=checksum,
        source="ADMIN", storage_key="skill.zip", risk_level="normal",
        frontmatter={"result_contract": {
            "version": 1, "profile": "skill-review", "checksum": checksum,
            "entrypoint": "scripts/check.py",
        }},
    )
    store = NfsArtifactStore(tmp_path / "artifacts")
    tool = SkillToolSet(
        cache=SkillArtifactCache(store, tmp_path / "cache"),
        skills=[skill],
        timeout_sec=10,
        executor=_dev_executor(),
        draft_tools=DraftLoader(),  # type: ignore[arg-type]
        workspace_dir=tmp_path / "workspace",
    )
    execute = dict(
        ready_dir=review_dir, input_data={}, skill=skill, call_id="review-test",
    )
    with pytest.raises(ToolError, match="workspace-relative"):
        await tool._execute(**execute, argv=("--target", str(target_dir)))  # type: ignore[arg-type]
    result = await tool._execute(  # type: ignore[arg-type]
        **execute, argv=("--target", f"skill-drafts/{draft_key}", "--format", "json")
    )
    payload = json.loads(result.content)
    assert keys == [draft_key]
    assert result.outcome.business_status == conclusion
    assert payload["execution_status"] == ("FAILED" if exit_code else "COMPLETED")
    assert payload["exit_code"] == exit_code
    assert result.outcome.retryable is False
    assert result.outcome.review_progress is not None
    identity_findings = [item for item in payload["result"]["findings"] if item["rule"] == "SS-R003"]
    assert all(f"directory name '{draft_key}'" in item["message"] for item in identity_findings)
    assert payload["result"]["reviewed_draft"]["draft_id"] == draft_id
    assert payload["result"]["reviewed_draft"]["revision"] == 9


async def test_missing_contract_pipeline_audit_and_finalization(tmp_path: Path) -> None:
    from muad_agent_core.agent.termination import FailureState, TerminationSnapshot
    from muad_agent_core.tools.pipeline import ToolExecutionPipeline
    from muad_agent_runtime.application.executor import _audit_diagnostic
    from muad_agent_runtime.application.finalization import (
        ToolCallRecord,
        build_finalization_facts,
        render_finalization,
    )

    env = _env_for(tmp_path, {"SKILL.md": SKILL_MD})
    pipeline = ToolExecutionPipeline(registry=env.registry)
    result = await pipeline.execute(pipeline.prepare(
        call_id="bad", tool_name="execute",
        arguments={"target": "skill", "skill_key": SKILL_KEY, "input": {"token": "private"}},
    ))
    outcome = result.result.outcome
    diagnostic = _audit_diagnostic(outcome)
    assert diagnostic == {
        "detail": {"reason": "CONTRACT_MISSING", "repair": "REIMPORT_SKILL"},
        "action_owner": "ADMIN",
    }
    assert outcome.retryable is False
    facts = build_finalization_facts(
        error_code="RUN_NO_PROGRESS",
        snapshot=TerminationSnapshot(
            status="NO_PROGRESS", failure_state=FailureState(
                no_progress=True, no_progress_trigger_call_id="bad", no_progress_source_call_id="bad",
            ),
        ),
        tool_calls=[ToolCallRecord(
            tool_name="execute", tool_call_id="bad", status="ERROR", business_status="FAILED",
            failure_layer="TOOL", error_code=outcome.error_code, diagnostic=diagnostic,
        )],
    )
    for locale, expected in (("zh-CN", "技能缺少调用契约"), ("en-US", "lacks an invocation contract")):
        body = render_finalization(facts, locale=locale, include_technical=False)
        assert expected in body and "private" not in body


async def test_search_resource_reports_invalid_utf8_after_hit_limit(tmp_path: Path) -> None:
    path = "references/invalid.txt"
    env = _env_for(tmp_path, {"SKILL.md": SKILL_MD, path: b"hit\nhit\n" + b"line\n" * 3000 + b"\xff"})
    payload = await _call(
        env.registry,
        SEARCH_SKILL_RESOURCE_TOOL,
        {"skill_key": SKILL_KEY, "path": path, "query": "hit", "max_hits": 1},
    )
    assert _error_code(payload) == "SKILL_RESOURCE_NOT_TEXT"



def test_skill_targets_are_frozen_platforms_even_if_the_call_claims_other_keys(skill_env: SkillEnv) -> None:
    skill = skill_env.skill.model_copy(update={"frontmatter": {"platforms": [" one ", "two", "one"]}})
    registry = build_skill_registry(cache=skill_env.cache, skills=(skill,), policy=AgentPolicy())
    targets = registry.get("execute").write_targets
    assert targets is not None
    assert targets({"target": "skill", "skill_key": f" {skill.key} ", "platforms": ["other"]}) == {
        f"skill:{skill.key}", "platform:one", "platform:two",
    }


def test_execute_targets_reject_invalid_platform_lists(skill_env: SkillEnv) -> None:
    skill = skill_env.skill.model_copy(update={"frontmatter": {"platforms": [" "]}})
    registry = build_skill_registry(cache=skill_env.cache, skills=(skill,), policy=AgentPolicy())
    targets = registry.get("execute").write_targets
    assert targets is not None
    with pytest.raises(ToolError) as invalid_skill:
        targets({"target": "skill", "skill_key": skill.key})
    assert invalid_skill.value.code == "SKILL_PLATFORMS_INVALID"
    assert invalid_skill.value.retryable is False
    with pytest.raises(ToolError) as invalid_call:
        targets({"target": "workspace", "platforms": []})
    assert invalid_call.value.code == "COMMON_VALIDATION_ERROR"
