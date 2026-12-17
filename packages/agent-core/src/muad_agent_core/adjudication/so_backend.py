"""原生 .so 审核后端（ctypes 形态），主流程可选装配之一。

C ABI（JSON-in/JSON-out，与 `AdjudicationRequest` 契约对齐）：

    const char* muad_adjudicate(const char* req_json);  // 返回 malloc 串
    void        muad_free(const char* p);               // 可选；导出则用于释放返回串

- 入参 `req_json`：{"command_id","command_text","tool_name","source","effect"}
- 返回 JSON：{"decision":"allow|block|review|unavailable","reason":"..."}

安全约束：路径未配置 / 加载失败 / 调用异常 / 返回非法 → 一律 `unavailable_verdict`，
**绝不向执行层抛出**，交由 `settle(on_unavailable)` 收敛（不静默回落其它后端）。
`adjudicator_ref = so:<basename>@<sha256前12位>`。
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
from pathlib import Path
from typing import Any

from .contracts import (
    DECISIONS,
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)

# 原生调用是同步阻塞的：给一个硬上限，避免 .so 挂死拖垮主流程（超时按 unavailable 收敛）。
# 必须大于 .so 内部 LLM 调用超时（CMDINSPECT_LLM_TIMEOUT，dev 设为 15s）：否则主流程先超时，
# 底层线程仍在跑，slow-but-successful 的 LLM 裁决会被误判成 so_timeout。wait_for 只能放行
# 主流程，无法取消已在执行的 ctypes 线程。
_CALL_TIMEOUT_SECONDS = 20.0
_MAX_COMMAND_BYTES = 8 * 1024
_MAX_RESULT_BYTES = 64 * 1024


class SoAdjudicationBackend:
    """通过 ctypes 调用原生 `.so` 的审核后端。构造不抛，加载失败在裁决时返回 unavailable。"""

    def __init__(self, path: str, *, timeout_seconds: float | None = None) -> None:
        self._error = ""
        self._lib: ctypes.CDLL | None = None
        self._free: Any | None = None
        self._timeout_seconds = timeout_seconds
        if not path:
            self._error = "so_path_unset"
        else:
            try:
                lib = ctypes.CDLL(path)
                lib.muad_adjudicate.restype = ctypes.c_void_p
                lib.muad_adjudicate.argtypes = [ctypes.c_char_p]
                free = getattr(lib, "muad_free", None)
                if free is None:
                    # ABI 要求导出 muad_free；缺失就无法安全释放返回串，视为不可用而非泄漏。
                    self._error = "so_abi_missing_free"
                else:
                    free.restype = None
                    free.argtypes = [ctypes.c_void_p]
                    self._lib = lib
                    self._free = free
            except Exception as exc:  # 加载失败 → 该后端恒 unavailable
                self._error = f"so_load_error:{type(exc).__name__}"
        self.adjudicator_ref = _so_ref(path)

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        if self._lib is None:
            return unavailable_verdict(self.adjudicator_ref, self._error or "so_unavailable")
        if len(request.command_text.encode("utf-8")) > _MAX_COMMAND_BYTES:
            return unavailable_verdict(self.adjudicator_ref, "command_too_long")
        payload = json.dumps(
            {
                "command_id": request.command_id,
                "command_text": request.command_text,
                "tool_name": request.tool_name,
                "source": request.source,
                "effect": request.effect,
            }
        ).encode("utf-8")
        try:
            # wait_for 只保证主流程不被挂死；底层原生调用本身无法取消，线程会自然结束。
            timeout = (
                _CALL_TIMEOUT_SECONDS
                if self._timeout_seconds is None
                else self._timeout_seconds
            )
            raw = await asyncio.wait_for(
                asyncio.to_thread(self._invoke, payload), timeout=timeout
            )
        except TimeoutError:
            return unavailable_verdict(self.adjudicator_ref, "so_timeout")
        except Exception as exc:  # 原生崩溃隔离不了的异常也兜住
            return unavailable_verdict(self.adjudicator_ref, type(exc).__name__)
        return self._to_verdict(raw)

    def _invoke(self, payload: bytes) -> bytes | None:
        assert self._lib is not None
        pointer = self._lib.muad_adjudicate(payload)
        if not pointer:
            return None
        try:
            # ABI 契约：`muad_adjudicate` 返回 malloc 的 **NUL 结尾** UTF-8 JSON，总长 ≤
            # `_MAX_RESULT_BYTES`。此处读到 NUL 为止；超长由 `_to_verdict` 统一拒绝。刻意不强制
            # 读取固定长度，避免对提供方未知大小的缓冲区越界读。
            return ctypes.string_at(pointer)
        finally:
            if self._free is not None:
                try:
                    self._free(pointer)
                except Exception:
                    pass

    def _to_verdict(self, raw: bytes | None) -> AdjudicationVerdict:
        if not raw:
            return unavailable_verdict(self.adjudicator_ref, "empty_result")
        if len(raw) > _MAX_RESULT_BYTES:
            return unavailable_verdict(self.adjudicator_ref, "result_too_large")
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return unavailable_verdict(self.adjudicator_ref, "bad_json")
        decision = data.get("decision") if isinstance(data, dict) else None
        if decision not in DECISIONS:
            return unavailable_verdict(self.adjudicator_ref, "bad_decision")
        resolved: AdjudicationDecision = decision
        reason = data.get("reason") if isinstance(data, dict) else ""
        source = data.get("source") if isinstance(data, dict) else ""
        return AdjudicationVerdict(
            resolved, str(reason or ""), self.adjudicator_ref, str(source or "")
        )


def _so_ref(path: str) -> str:
    if not path:
        return "so:<unset>@0"
    try:
        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
    except Exception:
        digest = "0"
    return f"so:{Path(path).name}@{digest}"


def build_so_backend(path: str, *, timeout_seconds: float | None = None) -> SoAdjudicationBackend:
    """按配置路径构建 so 后端；路径空/加载失败不抛，裁决时返回 unavailable。"""
    return SoAdjudicationBackend(path, timeout_seconds=timeout_seconds)
