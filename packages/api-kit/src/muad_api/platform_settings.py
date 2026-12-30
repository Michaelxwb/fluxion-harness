"""Console 平台设置读取。连接由创建者关闭，读取失败由发起方计一次。"""

from functools import cached_property
from typing import Final, Literal

import httpx
from muad_contracts.platform_settings import PlatformSettingsError, PlatformSettingsSnapshot

from .error_codes import ErrorCode
from .errors import AppError
from .metrics import inc_counter
from .response import decode_json_or_none, nested_or_top_error_code

PLATFORM_SETTINGS_PATH: Final = "/internal/v1/platform-settings"
PLATFORM_SETTINGS_TIMEOUT_SEC: Final = 5.0
PLATFORM_SETTINGS_FETCH_METRIC: Final = "platform_settings_fetch_total"
type SettingsCaller = Literal["runtime", "worker", "gateway", "connector"]


class ConsolePlatformSettingsClient:
    def __init__(
        self,
        base_url: str,
        *,
        caller: SettingsCaller,
        service_token: str | None = None,
        timeout_sec: float = PLATFORM_SETTINGS_TIMEOUT_SEC,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._caller = caller
        self._service_token = service_token
        self._owns_client = client is None
        # Runtime 自建池在构造时校验地址，其余调用方由首次请求校验。
        self._client = client if client is not None else httpx.AsyncClient(
            base_url=base_url if caller == "runtime" else "", timeout=timeout_sec, transport=transport
        )

    @cached_property
    def _url(self) -> httpx.URL:
        # 首次读取时解析绝对地址，保留部署前缀。共享控制池无需指定目标。
        return httpx.URL(self._base_url + PLATFORM_SETTINGS_PATH)

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
        headers = {"X-Tenant-Id": tenant_id, "X-Caller-Service": self._caller}
        if self._service_token:
            headers["X-Internal-Service"] = self._service_token
        if trace_id:
            headers["X-Trace-Id"] = trace_id
        try:
            response = await self._client.get(self._url, headers=headers)
        except httpx.HTTPError as exc:
            raise self._failure() from exc
        payload = decode_json_or_none(response)
        if response.status_code >= 400:
            raise self._failure(nested_or_top_error_code(payload))
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise self._failure()
        try:
            return PlatformSettingsSnapshot.from_fields(
                revision=data.get("revision"), settings=data.get("settings")
            )
        except PlatformSettingsError as exc:
            raise self._failure() from exc

    def _failure(self, code: str = ErrorCode.COMMON_INTERNAL_ERROR) -> AppError:
        inc_counter(PLATFORM_SETTINGS_FETCH_METRIC, 1, {"caller": self._caller, "result": "failed"})
        return AppError(code)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
