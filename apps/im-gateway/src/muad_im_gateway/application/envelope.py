from __future__ import annotations

from typing import Any

import httpx
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_logging import get_logger
from pydantic import BaseModel, ValidationError

logger = get_logger(__name__)


def error_code_from_payload(payload: Any) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            if isinstance(code, str) and code:
                return code
        code = payload.get("code")
        if isinstance(code, str) and code:
            return code
    return str(ErrorCode.COMMON_INTERNAL_ERROR)


def error_data_from_payload(payload: Any) -> Any:
    """错误封套的 `data`（游标窗口等稳定事实）：Owner 说了什么就原样带出，不补造字段。"""
    if isinstance(payload, dict):
        data = payload.get("data")
        return data if isinstance(data, dict) else None
    return None


def message_args_from_payload(payload: Any) -> dict[str, Any] | None:
    """错误封套的模板参数（如 `{limit}`）：Owner 渲染文案时用的同一组参数，原样带回。

    两个服务共用同一份 catalog（`settings.api_messages_file`），因此 gateway 用这组参数
    重渲染即可得到与 Owner 完全一致的文案；缺失时返回 None，退回不带参数的既有行为。
    """
    if isinstance(payload, dict):
        args = payload.get("message_args")
        if isinstance(args, dict) and args:
            return args
    return None


async def decode_error_payload(response: httpx.Response) -> Any:
    await response.aread()
    try:
        return response.json()
    except ValueError:
        return None


def decode_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def require_data_model[ContractT: BaseModel](
    response: httpx.Response, model: type[ContractT]
) -> ContractT:
    """真实封套 → 强类型 data。

    坏 JSON、缺 data、字段不符都显式失败为 `COMMON_INTERNAL_ERROR`；
    异常只携带稳定 code，不回显内部 URL 或响应体。
    """
    body = decode_json(response)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        logger.warning("gateway_contract_violation", extra={"contract": model.__name__, "reason": "data"})
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        logger.warning("gateway_contract_violation", extra={"contract": model.__name__, "reason": "fields"})
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc


def require_data_dict(payload: Any) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return data

