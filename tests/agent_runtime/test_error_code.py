"""FX-04：run 事件可可靠携带结构化 `error_code`（TASK-003）。

覆盖三段链路（纯内存，不建库、不连 Postgres，不触模型/租约）：

1. **枚举**：`MSS_TICKET_INVALID` / `CAPACITY_EXCEEDED` 存在，且对外字符串值是 UPPER_SNAKE
   ——与 `WebchatSafeError.code` 的 `^[A-Z][A-Z0-9_]+$` 正则及既有码风格一致。
2. **终态写入**：工具/执行侧抛出的 `AppError` 经 executor 回到 `run_service` 后，
   `_error_code_for`（`_finalize_failed_once` 写终态 `payload["error_code"]` 所用的同一映射）
   产出该码。
3. **公开透传**：`public_events`（Runtime 公开投影）与 `webchat_streams`（网关公开投影）
   把同一 `error_code` 透传到 `run.error.code`。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from muad_api import AppError
from muad_api.error_codes import ErrorCode

pytestmark = pytest.mark.unit

#: 本任务新增、必须可靠上浮到 run.error.code 的两个码。
NEW_CODES: tuple[ErrorCode, ...] = (
    ErrorCode.MSS_TICKET_INVALID,
    ErrorCode.CAPACITY_EXCEEDED,
)

#: 公开契约对 run.error.code 的词表约束（`WebchatSafeError.code`）。
WIRE_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]+$")
TIMESTAMP = datetime(2026, 11, 8, 3, 15, 35, tzinfo=UTC)


@dataclass
class _CanonicalRow:
    """`CanonicalRow` 协议的最小内存实现（public_events 只读这些字段）。"""

    id: uuid.UUID
    conversation_id: uuid.UUID
    run_id: uuid.UUID
    seq: int
    event_type: str
    stream_type: str | None
    payload_json: dict[str, object]
    artifact_id: uuid.UUID | None
    create_time: datetime


def test_new_codes_exist_with_expected_wire_values() -> None:
    """两枚举存在，对外字符串符合项目 UPPER_SNAKE 风格（与公开契约正则一致）。"""
    assert ErrorCode.MSS_TICKET_INVALID.value == "MSS_TICKET_INVALID"
    assert ErrorCode.CAPACITY_EXCEEDED.value == "CAPACITY_EXCEEDED"
    for code in NEW_CODES:
        assert WIRE_CODE_PATTERN.match(code.value), code.value


@pytest.mark.parametrize("code", NEW_CODES, ids=lambda item: item.value)
def test_tool_execution_error_surfaces_as_run_terminal_error_code(code: ErrorCode) -> None:
    """工具/执行侧抛出的 AppError → run 终态 error_code 等于该码。"""
    from muad_agent_runtime.application.run_service import _error_code_for

    resolved = _error_code_for(AppError(code))
    assert resolved == code.value


@pytest.mark.parametrize("code", NEW_CODES, ids=lambda item: item.value)
def test_public_events_projects_error_code_into_run_error(code: ErrorCode) -> None:
    """Runtime 公开投影：canonical run.failed 行 → run.error.code 等于该码。"""
    from muad_agent_runtime.application import public_events

    run_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    row = _CanonicalRow(
        id=uuid.uuid4(),
        conversation_id=conversation_id,
        run_id=run_id,
        seq=1,
        event_type="RUN_FAILED",
        stream_type="run.failed",
        payload_json={"status": "FAILED", "error_code": code.value},
        artifact_id=None,
        create_time=TIMESTAMP,
    )

    event = public_events.project_public_stream_event(row, {})
    assert event is not None
    assert event.type == "run.error"
    assert event.data.code == code.value


@pytest.mark.parametrize("code", NEW_CODES, ids=lambda item: item.value)
def test_gateway_projects_error_code_into_run_error(code: ErrorCode) -> None:
    """网关公开投影：canonical run.failed 帧 → run.error.code 等于该码。"""
    from muad_im_gateway.application.sse import SseEvent
    from muad_im_gateway.application.webchat_streams import WebchatPublicProjector

    run_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    projector = WebchatPublicProjector(run_id=run_id, conversation_id=conversation_id)

    projection = projector.project(
        SseEvent(
            type="run.failed",
            data={"status": "FAILED", "error_code": code.value},
            run_id=str(run_id),
            seq=1,
            timestamp="2026-11-08T03:15:35+00:00",
        )
    )
    assert projection is not None
    assert projection.type == "run.error"
    assert projection.data.code == code.value
