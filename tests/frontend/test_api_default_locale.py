"""API `msg` uses tenant default locale; page UI keeps the page i18n language."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

ROOT = Path("apps/console-platform/frontend/src")


def test_api_interceptor_uses_default_locale_not_page_locale() -> None:
    client = (ROOT / "api/client.ts").read_text(encoding="utf-8")
    stream = (ROOT / "api/stream.ts").read_text(encoding="utf-8")

    assert "setApiLocale" in client
    assert "currentApiLocale" in client
    assert "config.headers['X-Locale'] = currentApiLocale();" in client
    assert "X-Locale': currentApiLocale()" in stream
    assert "X-Locale': currentLocale()" not in stream


def test_default_locale_comes_from_console_and_webchat_session() -> None:
    console_auth = (ROOT / "auth/AuthContext.tsx").read_text(encoding="utf-8")
    console_api = (ROOT / "api/auth.ts").read_text(encoding="utf-8")
    webchat_types = (ROOT / "modules/webchat/types.ts").read_text(encoding="utf-8")
    webchat_auth = (ROOT / "modules/webchat/authenticationState.ts").read_text(encoding="utf-8")
    chat_page = (ROOT / "modules/webchat/ChatPage.tsx").read_text(encoding="utf-8")

    assert "default_locale" in console_api
    assert "setApiLocale(value.default_locale)" in console_auth
    assert "setApiLocale(account.default_locale)" in console_auth
    assert "default_locale:" in webchat_types
    assert "defaultLocale: core.session?.default_locale ?? null" in webchat_auth
    assert "setApiLocale(authDefaultLocale ?? replyLocale ?? null)" in chat_page
    settings = (ROOT / "modules/settings/hooks/usePlatformSettings.ts").read_text(encoding="utf-8")
    assert "setApiLocale(locale)" in settings
