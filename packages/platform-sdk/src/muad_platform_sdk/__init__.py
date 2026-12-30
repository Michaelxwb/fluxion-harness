"""Resolve public SDK exports on demand so Skill egress hooks stay lightweight."""

from typing import TYPE_CHECKING

_export_modules = {
    "RedisPlatformSessionManager": ".session",
    "MSSAdapter": ".adapter",
    "MSSServerAdapter": ".adapter",
    "PlatformAuthError": ".adapter",
    "CREDENTIAL_SCHEMA": ".adapter",
    "NONE_ACTOR_SCOPE": ".session",
    "PLATFORM_CONFIG_SCHEMA": ".adapter",
    "GenericHttpAdapter": ".adapter",
    "SESSION_INDEX_PREFIX": ".session",
    "SESSION_KEY_PREFIX": ".session",
    "PlatformAdapter": ".adapter",
    "PlatformAdapterAlreadyRegistered": ".adapter",
    "PlatformAdapterNotFound": ".adapter",
    "PlatformAdapterRegistry": ".adapter",
    "PlatformClient": ".client",
    "PlatformConfig": ".types",
    "PlatformRequest": ".types",
    "EgressAccess": ".egress_client",
    "RuntimeEgressClient": ".egress_client",
    "PlatformSession": ".types",
    "PlatformSessionManager": ".session",
    "RedisPlatformSessionInvalidator": ".session",
    "PlatformTarget": ".types",
    "PreparedRequest": ".types",
    "SecretValue": ".types",
    "SessionMode": ".types",
    "SessionRequest": ".session",
    "PlatformScope": ".skill_access",
    "SkillPlatformContext": ".skill_access",
    "platform_session_key": ".session",
    "platform_sessions_index_key": ".session",
    "shared_actor_scope": ".session",
    "user_actor_scope": ".session",
}
__all__ = list(_export_modules)

if TYPE_CHECKING:
    from .adapter import CREDENTIAL_SCHEMA as CREDENTIAL_SCHEMA
    from .adapter import PLATFORM_CONFIG_SCHEMA as PLATFORM_CONFIG_SCHEMA
    from .adapter import GenericHttpAdapter as GenericHttpAdapter
    from .adapter import MSSAdapter as MSSAdapter
    from .adapter import MSSServerAdapter as MSSServerAdapter
    from .adapter import PlatformAdapter as PlatformAdapter
    from .adapter import PlatformAdapterAlreadyRegistered as PlatformAdapterAlreadyRegistered
    from .adapter import PlatformAdapterNotFound as PlatformAdapterNotFound
    from .adapter import PlatformAdapterRegistry as PlatformAdapterRegistry
    from .adapter import PlatformAuthError as PlatformAuthError
    from .client import PlatformClient as PlatformClient
    from .egress_client import EgressAccess as EgressAccess
    from .egress_client import RuntimeEgressClient as RuntimeEgressClient
    from .session import NONE_ACTOR_SCOPE as NONE_ACTOR_SCOPE
    from .session import SESSION_INDEX_PREFIX as SESSION_INDEX_PREFIX
    from .session import SESSION_KEY_PREFIX as SESSION_KEY_PREFIX
    from .session import PlatformSessionManager as PlatformSessionManager
    from .session import RedisPlatformSessionInvalidator as RedisPlatformSessionInvalidator
    from .session import RedisPlatformSessionManager as RedisPlatformSessionManager
    from .session import SessionRequest as SessionRequest
    from .session import platform_session_key as platform_session_key
    from .session import platform_sessions_index_key as platform_sessions_index_key
    from .session import shared_actor_scope as shared_actor_scope
    from .session import user_actor_scope as user_actor_scope
    from .skill_access import PlatformScope as PlatformScope
    from .skill_access import SkillPlatformContext as SkillPlatformContext
    from .types import PlatformConfig as PlatformConfig
    from .types import PlatformRequest as PlatformRequest
    from .types import PlatformSession as PlatformSession
    from .types import PlatformTarget as PlatformTarget
    from .types import PreparedRequest as PreparedRequest
    from .types import SecretValue as SecretValue
    from .types import SessionMode as SessionMode
else:
    from importlib import import_module as _import_module

    def __getattr__(name: str) -> object:
        module = _export_modules.get(name)
        if module is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        value: object = getattr(_import_module(module, __name__), name)
        globals()[name] = value
        return value

    def __dir__() -> list[str]:
        return sorted(set(globals()).union(__all__))
