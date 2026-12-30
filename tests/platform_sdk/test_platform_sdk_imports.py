"""Public SDK exports and the system-site import path used by Skill subprocesses."""

import asyncio
import os
import subprocess
import sys
from unittest.mock import AsyncMock

import muad_platform_sdk as sdk
import pytest
from muad_platform_sdk import adapter, client, egress_client, session, skill_access, types
from muad_platform_sdk.egress_ipc import InvocationEgressBroker


@pytest.mark.integration
async def test_skill_startup_installs_egress_without_loading_host_dependencies() -> None:
    # The pytest process already imports SDK clients during collection.
    probe = """
import sys
import muad_egress_site
import muad_platform_sdk as sdk

assert muad_egress_site.ready()
assert "requests" in sys.modules
assert set(sdk.__all__) <= set(dir(sdk))
unexpected = {"sqlalchemy", "fastapi", "redis"}.intersection(sys.modules)
assert not unexpected, unexpected
assert not set(sdk.__all__).intersection(vars(sdk))

from muad_platform_sdk import PlatformClient
assert PlatformClient is vars(sdk)["PlatformClient"]
assert "muad_platform_sdk.skill_access" not in sys.modules
"""
    async with InvocationEgressBroker.for_tracing(
        observe=AsyncMock(),
        deadline_seconds=15,
        cleanup_seconds=1,
    ) as broker:
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-B", "-c", probe],
            env={**os.environ, "MUAD_EGRESS_SOCKET": str(broker.socket_path)},
            capture_output=True,
            text=True,
            timeout=15,
        )
    assert result.returncode == 0, result.stderr


@pytest.mark.contract
def test_public_exports_resolve_to_their_original_objects() -> None:
    sources = {
        adapter: adapter.__all__,
        session: session.__all__,
        client: ["PlatformClient"],
        egress_client: ["EgressAccess", "RuntimeEgressClient"],
        skill_access: ["PlatformScope", "SkillPlatformContext"],
        types: [
            "PlatformConfig",
            "PlatformRequest",
            "PlatformSession",
            "PlatformTarget",
            "PreparedRequest",
            "SecretValue",
            "SessionMode",
        ],
    }
    assert set(sdk.__all__) == {name for names in sources.values() for name in names}
    for module, names in sources.items():
        for name in names:
            assert getattr(sdk, name) is getattr(module, name)
            assert vars(sdk)[name] is getattr(module, name)
    assert not hasattr(sdk, "unknown_export")
