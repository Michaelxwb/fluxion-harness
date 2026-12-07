"""Normalized error envelope between skills/adapters and the agent runtime.

Platforms return different shapes (JSON ``code``/``msg``, plain text, HTML,
empty bodies).  The skill/adapter owns that normalization; the runtime only
reads this envelope and never guesses a platform schema.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class PlatformErrorDetail(BaseModel):
    """Optional platform detail, already redacted/clipped by the adapter."""

    code: str | int | None = None
    message: str | None = Field(default=None, max_length=2000)


class AgentErrorEnvelope(BaseModel):
    """Stable error shape emitted by a skill/adapter."""

    code: str = Field(min_length=1, max_length=200)
    message: str | None = Field(default=None, max_length=2000)
    #: Catalog key for a localized, adapter-owned explanation.  The runtime
    #: resolves it with the run locale and falls back to ``message``.
    message_key: str | None = Field(default=None, max_length=200)
    message_args: dict[str, str] | None = None
    platform: PlatformErrorDetail | None = None
    retryable: bool = False


__all__ = ["AgentErrorEnvelope", "PlatformErrorDetail"]
