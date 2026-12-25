"""审核配置单一解析器（design §3.4.2）：优先冻结快照，否则部署级 env；并校验配置合法性。

本期配置来源为平台/环境变量（多租户运行期设置后置）；所有调用方统一经此入口，
避免各自散落地读 env/快照。`resolve` 返回已校验的 `AdjudicationSettings`。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .settings import AdjudicationSettings


class AdjudicationConfigResolver:
    """单一配置读取入口（env/冻结快照 → 已校验的 AdjudicationSettings）。"""

    @staticmethod
    def resolve(
        frozen: Mapping[str, Any] | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> AdjudicationSettings:
        if isinstance(frozen, Mapping) and frozen:
            settings = AdjudicationSettings.parse(dict(frozen))
        else:
            settings = AdjudicationSettings.from_env(env)
        settings.validate()
        return settings
