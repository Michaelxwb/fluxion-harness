"""Runtime 测试为每个独立设置源创建自己的 HTTP 客户端。"""

from muad_api.platform_settings import PLATFORM_SETTINGS_TIMEOUT_SEC, ConsolePlatformSettingsClient

from tests.internal_service import TOKEN


def runtime_settings_client(
    url: str, *, timeout_sec: float = PLATFORM_SETTINGS_TIMEOUT_SEC
) -> ConsolePlatformSettingsClient:
    return ConsolePlatformSettingsClient(url, caller="runtime", service_token=TOKEN, timeout_sec=timeout_sec)
