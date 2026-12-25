"""No-rules and configuration errors never become accidental local fallback."""

import pytest
from muad_common import SharedSettings
from muad_contracts.egress_budget import resolve_egress_budget
from muad_platform_sdk.configured_egress import configured_host_egress
from muad_platform_sdk.shared_redis import MeteringUnavailable


def forbidden():
    pytest.fail("disabled assembly must not capture source ownership")


async def test_unlimited_config_does_not_open_storage_or_require_source(monkeypatch):
    import muad_platform_sdk.configured_egress as module

    monkeypatch.setattr(module, "create_redis_client", lambda *a, **k: pytest.fail("Redis constructed"))
    settings = SharedSettings(_env_file=None)
    async with configured_host_egress(
        settings=settings,
        policy=resolve_egress_budget({}),
        skill_keys=(),
        session_factory=None,
        claim=forbidden,
        reader=None,
        minimum_stop_margin_seconds=0,
    ) as host:
        assert host is None


async def test_configured_budget_without_host_configuration_is_rejected():
    settings = SharedSettings(_env_file=None)
    with pytest.raises(MeteringUnavailable, match="storage"):
        async with configured_host_egress(
            settings=settings,
            policy=resolve_egress_budget({"execution": {"max_requests": 50}}),
            skill_keys=(),
            session_factory=None,
            claim=forbidden,
            reader=None,
            minimum_stop_margin_seconds=0,
        ):
            pytest.fail("configured budget silently bypassed")


async def test_unsupported_frozen_dimensions_do_not_become_unlimited():
    settings = SharedSettings(_env_file=None)
    with pytest.raises(MeteringUnavailable, match="configuration unsupported"):
        async with configured_host_egress(
            settings=settings,
            policy=resolve_egress_budget({"execution": {"max_inflight": 2}}),
            skill_keys=(),
            session_factory=None,
            claim=forbidden,
            reader=None,
            minimum_stop_margin_seconds=0,
        ):
            pytest.fail("unsupported budget silently bypassed")


async def test_console_empty_policy_never_constructs_limiter(monkeypatch):
    import muad_platform_sdk.configured_egress as module
    from muad_contracts.shared_egress import SharedEgressPolicy

    async def empty(*args):
        return SharedEgressPolicy()

    monkeypatch.setattr(module, "load_console_egress_policy", empty)
    monkeypatch.setattr(module, "create_redis_client", lambda *a, **k: pytest.fail("Redis constructed"))
    async with configured_host_egress(
        settings=SharedSettings(_env_file=None),
        policy=resolve_egress_budget({}),
        skill_keys=(),
        session_factory=None,
        claim=forbidden,
        reader=None,
        minimum_stop_margin_seconds=0,
        tenant_id="tenant",
    ) as host:
        assert host is None


async def test_settings_only_budget_assembly_needs_no_configuration_file(monkeypatch):
    from types import SimpleNamespace

    from muad_platform_sdk import configured_egress as module

    captured = {}

    class Redis:
        async def aclose(self):
            captured["closed"] = True

    async def create(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr(module, "create_redis_client", lambda *a, **k: Redis())
    monkeypatch.setattr(module.HostEgressExecution, "create", create)

    async def provision(*args):
        return False

    monkeypatch.setattr(module, "provision_tenant_domain", provision)
    settings = SharedSettings(
        _env_file=None,
        egress_meter_domain="test-domain",
        egress_meter_epoch="test-epoch",
        egress_http_read_timeout_sec=7,
        egress_cleanup_sec=2,
        egress_stop_margin_sec=12,
    )
    async with configured_host_egress(
        settings=settings,
        policy=resolve_egress_budget({"execution": {"max_requests": 2}}),
        skill_keys=(),
        session_factory=lambda: "sessions",
        claim=lambda: SimpleNamespace(tenant_id="tenant"),
        reader=None,
        minimum_stop_margin_seconds=8,
    ):
        pass
    assert captured["settings"].domain == "test-domain"
    assert captured["settings"].epoch == "test-epoch"
    assert captured["settings"].lifetime.timeout_seconds == 7
    assert captured["closed"]


async def test_failed_host_creation_closes_redis_once(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from muad_platform_sdk import configured_egress as module

    redis = AsyncMock()
    monkeypatch.setattr(module, "create_redis_client", lambda *args, **kwargs: redis)
    monkeypatch.setattr(module, "_publish_policy", AsyncMock())
    monkeypatch.setattr(module.HostEgressExecution, "create", AsyncMock(side_effect=RuntimeError("init")))
    with pytest.raises(RuntimeError, match="init"):
        async with configured_host_egress(
            settings=SharedSettings(_env_file=None, egress_meter_domain="test", egress_meter_epoch="test"),
            policy=resolve_egress_budget({"execution": {"max_requests": 2}}),
            skill_keys=(),
            session_factory=lambda: "sessions",
            claim=lambda: SimpleNamespace(tenant_id="tenant"),
            reader=None,
            minimum_stop_margin_seconds=0,
        ):
            pytest.fail("startup failed before the caller could own the host")
    redis.aclose.assert_awaited_once_with()


async def test_invalid_lifecycle_is_rejected_before_redis(monkeypatch):
    import muad_platform_sdk.configured_egress as module

    monkeypatch.setattr(module, "create_redis_client", lambda *a, **k: pytest.fail("Redis constructed"))
    settings = SharedSettings(_env_file=None, egress_http_read_timeout_sec=2, egress_renewal_interval_sec=3)
    with pytest.raises(MeteringUnavailable, match="lifecycle"):
        async with configured_host_egress(
            settings=settings,
            policy=resolve_egress_budget({"execution": {"max_requests": 2}}),
            skill_keys=(),
            session_factory=None,
            claim=forbidden,
            reader=None,
            minimum_stop_margin_seconds=0,
        ):
            pytest.fail("invalid renewal interval admitted")


async def test_active_hold_defers_host_and_redis_close_until_released(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from muad_platform_sdk import configured_egress as module

    closed: list[str] = []
    release = asyncio.Event()

    class Redis:
        async def aclose(self):
            closed.append("redis")

    class Root:
        def __init__(self):
            self.closer_task = None

        def has_active_ownership(self):
            return not release.is_set()

        def schedule_resource_closer(self, closer):
            async def run():
                await release.wait()
                await closer()

            self.closer_task = asyncio.create_task(run())

        async def aclose(self):
            closed.append("host")

    root = Root()

    async def create(**kwargs):
        return root

    async def provision(*args):
        return False

    monkeypatch.setattr(module, "create_redis_client", lambda *a, **k: Redis())
    monkeypatch.setattr(module.HostEgressExecution, "create", create)
    monkeypatch.setattr(module, "provision_tenant_domain", provision)
    settings = SharedSettings(
        _env_file=None,
        egress_meter_domain="test-domain",
        egress_meter_epoch="test-epoch",
        egress_http_read_timeout_sec=7,
        egress_cleanup_sec=2,
        egress_stop_margin_sec=12,
    )
    async with configured_host_egress(
        settings=settings,
        policy=resolve_egress_budget({"execution": {"max_requests": 2}}),
        skill_keys=(),
        session_factory=lambda: "sessions",
        claim=lambda: SimpleNamespace(tenant_id="tenant"),
        reader=None,
        minimum_stop_margin_seconds=8,
    ) as host:
        assert host is root
    assert closed == [], "active local-skill hold must defer host and Redis close"
    release.set()
    assert root.closer_task is not None
    await asyncio.wait_for(root.closer_task, 1)
    assert closed == ["host", "redis"]
