"""Gateway 出站 HTTP 客户端装配（design §3.7「启动/部署配置」；TASK-096）。

- **预算唯一来源是 `SharedSettings`**：池大小（连接/keepalive）与超时（连接/池/读）都从 typed
  字段读，本模块不复制默认值；非法预算在 `SharedSettings` 构造时显式失败，不做静默回落。
- **按调用类别分池**：控制（Console 短控制/认证/设置）、stream（Runtime 持久事件流）、上传
  （webchat 上传流程的受信登记）、业务出站（Runtime 历史/资源/交付/产物解析）各自建池、互不
  共享连接（design §3.7「短控制/SSE/…/业务分池」）。
- **只建本进程真实调用的池**（design §3.7「实例只创建实际需要的池」）：Gateway 不调用模型
  供应商与 MCP（前者在 Runtime/Console，后者在 Runtime），所以这里只有
  control/stream/upload/egress；model/mcp 池名在这里**显式失败**，不会静默按别的池预算造一个
  没人用的池。
- **期限来自启动设置**：各池读超时是 typed 字段（`*_HTTP_READ_TIMEOUT_SEC`），装配根不重抄；
  业务调用另外还受原对象 deadline 约束（TASK-035）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Literal

import httpcore
import httpx
from httpcore._async.connection_pool import AsyncPoolRequest
from httpcore._async.interfaces import AsyncConnectionInterface
from muad_api.metrics import record_duration, set_gauge
from muad_common import SharedSettings

#: 本进程真实调用的出站池（design §3.7 池名；「实例只创建实际需要的池」）。
GATEWAY_HTTP_POOLS: tuple[str, ...] = ("control", "stream", "upload", "egress")

HttpPoolName = Literal["control", "stream", "upload", "egress"]


def _require_gateway_pool(pool: str) -> None:
    """本进程不建的池显式失败：不静默按别的池预算造一个没人调用的池（design §3.7）。"""
    if pool not in GATEWAY_HTTP_POOLS:
        raise ValueError(
            f"gateway has no {pool!r} pool: this process makes no {pool!r} calls "
            f"(expected one of {GATEWAY_HTTP_POOLS})"
        )


def pool_limits(settings: SharedSettings, pool: HttpPoolName) -> httpx.Limits:
    """池连接预算：connections/keepalive 直接取自启动设置（不复制默认值）。"""
    _require_gateway_pool(pool)
    if pool == "control":
        return httpx.Limits(
            max_connections=settings.control_http_max_connections,
            max_keepalive_connections=settings.control_http_max_keepalive,
        )
    if pool == "stream":
        return httpx.Limits(
            max_connections=settings.stream_http_max_connections,
            max_keepalive_connections=settings.stream_http_max_keepalive,
        )
    if pool == "upload":
        return httpx.Limits(
            max_connections=settings.upload_http_max_connections,
            max_keepalive_connections=settings.upload_http_max_keepalive,
        )
    return httpx.Limits(
        max_connections=settings.egress_http_max_connections,
        max_keepalive_connections=settings.egress_http_max_keepalive,
    )


def pool_timeout(settings: SharedSettings, pool: HttpPoolName) -> httpx.Timeout:
    """池期限预算：连接/池超时全进程统一，读超时按调用类别（§3.7 `*_HTTP_READ_TIMEOUT_SEC`）。"""
    _require_gateway_pool(pool)
    if pool == "control":
        read = settings.control_http_read_timeout_sec
    elif pool == "stream":
        read = settings.stream_http_read_timeout_sec
    elif pool == "upload":
        read = settings.upload_http_read_timeout_sec
    else:
        read = settings.egress_http_read_timeout_sec
    return httpx.Timeout(
        read, connect=settings.http_connect_timeout_sec, pool=settings.http_pool_timeout_sec
    )


@dataclass(slots=True)
class _Usage:
    name: HttpPoolName
    active: int = 0
    peak: int = 0

    def change(self, count: int) -> None:
        self.active += count
        labels = {"pool": self.name}
        set_gauge("gateway_http_pool_active", self.active, labels)
        if self.active > self.peak:
            self.peak = self.active
            set_gauge("gateway_http_pool_peak", self.peak, labels)


class _MeasuredRequests(list[AsyncPoolRequest]):
    """httpcore 1.0 在此队列入队，流关闭或异常时移除。只观察当前客户端的分配。"""

    def __init__(self, usage: _Usage) -> None:
        super().__init__()
        self._usage = usage
        self._active: set[AsyncPoolRequest] = set()

    def append(self, item: AsyncPoolRequest) -> None:
        original = item.wait_for_connection
        clear = item.clear_connection
        started = time.monotonic()

        async def wait(timeout: float | None = None) -> AsyncConnectionInterface:
            status = "waited" if item.is_queued() else "immediate"
            try:
                connection = await original(timeout)
            except httpcore.PoolTimeout:
                status = "timeout"
                raise
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except BaseException:
                status = "failed"
                raise
            finally:
                record_duration("gateway_http_pool_acquire_seconds", time.monotonic() - started,
                                {"pool": self._usage.name, "status": status})
            self._active.add(item)
            self._usage.change(1)
            return connection

        def requeue() -> None:
            nonlocal started
            self._release(item)
            clear()
            started = time.monotonic()

        item.wait_for_connection = wait  # type: ignore[method-assign]
        item.clear_connection = requeue  # type: ignore[method-assign]
        super().append(item)

    def _release(self, item: AsyncPoolRequest) -> None:
        if item in self._active:
            self._active.remove(item)
            self._usage.change(-1)

    def remove(self, item: AsyncPoolRequest) -> None:
        super().remove(item)
        self._release(item)
        # 清理实例方法闭包，长流响应无需等待循环 GC。
        del item.wait_for_connection, item.clear_connection


def build_pool_client(settings: SharedSettings, pool: HttpPoolName) -> httpx.AsyncClient:
    """保留 HTTPX 的代理、重试、超时与原分配顺序，不额外排队。"""
    client = httpx.AsyncClient(timeout=pool_timeout(settings, pool), limits=pool_limits(settings, pool))
    if pool in ("stream", "egress"):
        usage = _Usage(pool)
        for transport in {client._transport, *client._mounts.values()}:
            if isinstance(transport, httpx.AsyncHTTPTransport):
                transport._pool._requests = _MeasuredRequests(usage)
    return client


@dataclass(frozen=True, slots=True)
class GatewayHttpPools:
    """Gateway 进程的出站池：装配根建、装配根关，调用方只借用（不各自再造一个池）。"""

    control: httpx.AsyncClient
    stream: httpx.AsyncClient
    upload: httpx.AsyncClient
    egress: httpx.AsyncClient

    async def aclose(self) -> None:
        await self.control.aclose()
        await self.stream.aclose()
        await self.upload.aclose()
        await self.egress.aclose()


def build_gateway_http_pools(settings: SharedSettings) -> GatewayHttpPools:
    """装配根建池入口：只建 `GATEWAY_HTTP_POOLS` 声明的池（design §3.7）。"""
    return GatewayHttpPools(
        control=build_pool_client(settings, "control"),
        stream=build_pool_client(settings, "stream"),
        upload=build_pool_client(settings, "upload"),
        egress=build_pool_client(settings, "egress"),
    )
