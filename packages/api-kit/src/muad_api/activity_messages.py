"""Shared access to the localized `activity_messages.fixed` catalog."""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

import yaml
from muad_common import process_settings


@lru_cache(maxsize=64)
def _fixed_templates(path: str) -> Mapping[str, Mapping[str, str]]:
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    raw = document.get("activity_messages") or {}
    fixed = raw.get("fixed")
    return fixed if isinstance(fixed, Mapping) else {}


class FixedActivityMessages:
    """按当前语言、英文、原键的顺序查找已加载的固定文案。"""

    def __init__(self, fixed: Mapping[str, Mapping[str, str]], locale: str) -> None:
        self._locale = locale
        self._fixed = fixed

    def fixed(self, key: str, **values: object) -> str:
        templates = self._fixed.get(key)
        if not isinstance(templates, Mapping):
            return key
        text = str(templates.get(self._locale) or templates.get("en-US") or key)
        return text.format(**values) if values else text


class ActivityMessages(FixedActivityMessages):
    def __init__(self, path: str, locale: str) -> None:
        super().__init__(_fixed_templates(path), locale)


def activity_messages(locale: str | None = None) -> ActivityMessages:
    settings = process_settings()
    return ActivityMessages(
        settings.api_messages_file,
        locale or "zh-CN",
    )


__all__ = ["ActivityMessages", "FixedActivityMessages", "activity_messages"]
