from __future__ import annotations

from typing import Any

from .error_codes import ErrorCode

TERMINAL_RUN_ADMISSION_ERRORS = frozenset(
    str(code)
    for code in (
        ErrorCode.RUN_BUSY,
        ErrorCode.MEMORY_CONFIRMATION_INVALID,
        ErrorCode.MEMORY_CONFIRMATION_EXPIRED,
        ErrorCode.HUMAN_INPUT_INVALID,
        ErrorCode.HUMAN_INPUT_CLOSED,
    )
)


class AppError(Exception):
    # 业务异常只携带 code + 可选模板参数，绝不携带用户可见 message。
    # rendered_message 例外：仅用于「转发上游已渲染好的文案」（如 im-gateway 转发
    # runtime 的错误），由上游产出、本层直接透传，不参与 catalog 重渲染，也绝不序列化到 wire。
    def __init__(
        self,
        code: str | ErrorCode,
        *,
        message_args: dict[str, Any] | None = None,
        data: Any = None,
        rendered_message: str | None = None,
    ) -> None:
        self.code = str(code)
        self.message_args = message_args or {}
        self.data = data
        self.rendered_message = rendered_message
        super().__init__(self.code)
