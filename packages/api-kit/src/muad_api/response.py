from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from .catalog import MessageCatalog
from .context import current_locale, current_request_id, current_trace_id
from .error_codes import ErrorCode
from .errors import AppError

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


class ApiResponse[T](BaseModel):
    code: str
    msg: str
    data: T | None = None
    trace_id: str
    request_id: str
    timestamp: str


@dataclass(frozen=True)
class Page:
    page: int
    page_size: int


def validate_page(page: int, page_size: int) -> Page:
    if page < 1 or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return Page(page=page, page_size=page_size)


def paginate(
    *,
    items: Sequence[Any],
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    total: int,
) -> dict[str, Any]:
    valid = validate_page(page, page_size)
    return {
        "items": list(items),
        "page": valid.page,
        "page_size": valid.page_size,
        "total": total,
    }


def build_response(
    catalog: MessageCatalog,
    *,
    code: str,
    data: Any = None,
    message_args: dict[str, Any] | None = None,
    rendered_message: str | None = None,
) -> ApiResponse[Any]:
    # rendered_message：上游已渲染好的文案（转发场景，如 im-gateway 转发 runtime 的错误）。
    # 有则直接作为 msg 透传，避免本层用 code 重渲染含占位符的模板时丢参、把 `{limit}`
    # 原样暴露给用户。不改变响应体结构（仍是标准 6 字段）。
    return ApiResponse(
        code=code,
        msg=rendered_message if rendered_message is not None else catalog.message(
            code, current_locale(), message_args
        ),
        data=data,
        trace_id=current_trace_id(),
        request_id=current_request_id(),
        timestamp=datetime.now(UTC).isoformat(),
    )


def ok(catalog: MessageCatalog, data: Any = None) -> ApiResponse[Any]:
    return build_response(catalog, code="0", data=data)
