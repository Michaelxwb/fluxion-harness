"""Bilingual catalog for agent-owned user-visible messages.

The catalog is data (``config/agent-messages.yaml``), not code.  It is a
startup asset: a missing or invalid file fails fast.  Unknown keys fall back to
a generic entry, and unknown locales fall back to zh-CN.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from muad_contracts.i18n import normalize_locale
from muad_logging import get_logger

logger = get_logger(__name__)

_REQUIRED_LOCALES = ("zh-CN", "en-US")
_FALLBACK_KEY = "agent.generic_error"
_configured_path: Path | None = None


def _default_path() -> Path:
    override = os.environ.get("AGENT_MESSAGES_FILE")
    return Path(override) if override else Path("config/agent-messages.yaml")


class AgentMessageCatalog:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else _default_path()
        self._messages = self._load()

    def _load(self) -> dict[str, dict[str, str]]:
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        messages = raw.get("messages")
        if not isinstance(messages, dict) or not messages:
            raise ValueError(f"invalid agent message catalog: {self.path}")
        normalized: dict[str, dict[str, str]] = {}
        for key, value in messages.items():
            if not isinstance(value, dict):
                raise ValueError(f"invalid agent message entry {key}: {value!r}")
            entry = {str(locale): str(text) for locale, text in value.items()}
            for locale in _REQUIRED_LOCALES:
                if not entry.get(locale):
                    raise ValueError(f"missing {locale} for agent message {key}")
            normalized[str(key)] = entry
        if _FALLBACK_KEY not in normalized:
            raise ValueError(f"agent message catalog must define {_FALLBACK_KEY}")
        return normalized

    def keys(self) -> frozenset[str]:
        return frozenset(self._messages)

    def has(self, key: str) -> bool:
        return key in self._messages

    def text(self, key: str, locale: str | None = None, **args: Any) -> str:
        entry = self._messages.get(key)
        if entry is None:
            logger.warning("agent_message_missing key=%s", key)
            entry = self._messages[_FALLBACK_KEY]
        normalized = normalize_locale(locale) or "zh-CN"
        template = entry.get(normalized) or entry["zh-CN"]
        try:
            return template.format(**args)
        except (KeyError, IndexError, ValueError):
            logger.warning("agent_message_format_failed key=%s", key, exc_info=True)
            return template


@lru_cache(maxsize=1)
def _catalog() -> AgentMessageCatalog:
    return AgentMessageCatalog(_configured_path)


def configure_agent_messages(path: str | Path | None = None) -> None:
    """Point the process at an explicit catalog and validate it at startup."""
    global _configured_path
    _configured_path = Path(path) if path is not None else None
    _catalog.cache_clear()
    _catalog()


def agent_message(key: str, locale: str | None = None, **args: Any) -> str:
    return _catalog().text(key, locale, **args)


def agent_message_has(key: str) -> bool:
    return _catalog().has(key)
