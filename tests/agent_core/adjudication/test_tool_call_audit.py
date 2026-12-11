"""TASK-013：任务审核裁决写入 `runtime.tool_call_audit`（task 归属、幂等、降级、断言）。"""

from __future__ import annotations

from uuid import uuid4

from muad_agent_core.adjudication.audit import command_hash
from muad_agent_worker.infrastructure.tool_call_audit import DatabaseToolCallAudit


class _Result:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _Session:
    def __init__(self, sink: list, *, rowcount: int = 1, error: Exception | None = None) -> None:
        self._sink = sink
        self._rowcount = rowcount
        self._error = error

    async def execute(self, stmt, params):  # noqa: ANN001 - 测试替身
        if self._error is not None:
            raise self._error
        self._sink.append((str(stmt), params))
        return _Result(self._rowcount)


class _Begin:
    def __init__(self, session: _Session) -> None:
        self._session = session

    async def __aenter__(self) -> _Session:
        return self._session

    async def __aexit__(self, *exc) -> bool:  # noqa: ANN002 - 测试替身
        return False


class _Maker:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def begin(self) -> _Begin:
        return _Begin(self._session)


def _writer(session: _Session, *, tenant_id=None, task_id=None) -> DatabaseToolCallAudit:
    return DatabaseToolCallAudit(
        _Maker(session),  # type: ignore[arg-type]
        tenant_id=tenant_id or uuid4(),
        task_id=task_id or uuid4(),
    )


def _audit(
    text: str,
    *,
    decision: str = "allow",
    ref: str = "builtin@1",
    mode: str = "ENFORCE",
    latency: int = 5,
) -> dict:
    return {
        "adjudication_decision": decision,
        "adjudicator_ref": ref,
        "final_command_hash": command_hash(text),
        "diagnostic_json": {
            "adjudication": {"decision": decision, "mode": mode, "latency_ms": latency}
        },
    }


async def test_record_writes_task_scoped_row() -> None:
    sink: list = []
    task_id = uuid4()
    writer = _writer(_Session(sink, rowcount=1), task_id=task_id)

    await writer.record(
        tool_call_id="call-1",
        tool_name="skill",
        tool_kind="SKILL",
        allowed=True,
        audit=_audit("echo hi"),
        decided_text="echo hi",
        arguments={"command": "echo hi"},
    )

    assert len(sink) == 1
    sql, params = sink[0]
    assert "INSERT INTO runtime.tool_call_audit" in sql
    assert "ON CONFLICT (task_id, tool_call_id)" in sql
    assert params["task_id"] == task_id
    assert params["tool_call_id"] == "call-1"
    assert params["status"] == "OK"
    assert params["adjudication_decision"] == "allow"
    assert params["adjudicator_ref"] == "builtin@1"
    assert params["final_command_hash"] == command_hash("echo hi")
    assert params["latency_ms"] == 5
    # task 行：run_id / conversation_id 由 SQL 常量写死为 NULL，不在绑定参数里。
    assert "run_id" not in params
    assert "conversation_id" not in params


async def test_record_denied_sets_deny_and_error() -> None:
    sink: list = []
    writer = _writer(_Session(sink))
    await writer.record(
        tool_call_id="call-2",
        tool_name="skill",
        tool_kind="SKILL",
        allowed=False,
        audit=_audit("rm -rf /", decision="block"),
        decided_text="rm -rf /",
        arguments={"command": "rm -rf /"},
        error_code="COMMAND_BLOCKED",
        error_message="blocked",
    )
    _, params = sink[0]
    assert params["status"] == "DENY"
    assert params["error_code"] == "COMMAND_BLOCKED"
    assert params["adjudication_decision"] == "block"


async def test_record_hash_mismatch_skips_write() -> None:
    sink: list = []
    writer = _writer(_Session(sink))
    # 落库 hash 与下发文本不符 → 审跑一致断言失败，不写库。
    await writer.record(
        tool_call_id="call-3",
        tool_name="skill",
        tool_kind="SKILL",
        allowed=True,
        audit=_audit("echo hi"),
        decided_text="rm -rf /",
        arguments={"command": "rm -rf /"},
    )
    assert sink == []


async def test_write_failure_is_swallowed() -> None:
    writer = _writer(_Session([], error=RuntimeError("db down")))
    # 审计是旁路：写失败不得抛出，不得阻断裁决。
    await writer.record(
        tool_call_id="call-4",
        tool_name="skill",
        tool_kind="SKILL",
        allowed=True,
        audit=_audit("echo hi"),
        decided_text="echo hi",
    )


async def test_conflict_does_not_raise() -> None:
    sink: list = []
    writer = _writer(_Session(sink, rowcount=0))  # 命中唯一键 → DO NOTHING
    await writer.record(
        tool_call_id="call-5",
        tool_name="skill",
        tool_kind="SKILL",
        allowed=True,
        audit=_audit("echo hi"),
        decided_text="echo hi",
    )
    assert len(sink) == 1  # 语句已执行，只是 0 行受影响


async def test_record_strips_nul_and_redacts() -> None:
    sink: list = []
    writer = _writer(_Session(sink))
    await writer.record(
        tool_call_id="call-6",
        tool_name="skill",
        tool_kind="SKILL",
        allowed=True,
        audit=_audit("echo hi"),
        decided_text="echo hi",
        arguments={"command": "echo \x00hi", "password": "s3cr3t"},
    )
    _, params = sink[0]
    assert "\x00" not in params["args_preview"]
    assert "s3cr3t" not in params["args_preview"]
