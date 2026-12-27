def test_egress_admin_rules_json_is_validated_and_round_trips():
    from muad_contracts.platform_settings import egress_rules_from_settings, parse_platform_settings

    rules_json = (
        '[{"method":"GET",'
        '"path_template":"/assets/{id}","target_instance_id":"assets",'
        '"route_id":"GET /assets","max_requests":50,"window_requests":50,'
        '"window_seconds":60,"max_inflight":4}]'
    )
    settings = parse_platform_settings(
        {
            "egress": {
                "enabled": True,
                "rules_json": rules_json,
            }
        }
    )
    rules = egress_rules_from_settings(settings.egress)
    assert rules[0]["route_id"] == "GET /assets/{id}"


def test_read_snapshot_has_independent_defaults_and_no_field_aliases() -> None:
    from dataclasses import FrozenInstanceError

    import pytest
    from muad_contracts.platform_settings import PlatformSettingsError, PlatformSettingsSnapshot

    parse = PlatformSettingsSnapshot.from_fields
    empty = PlatformSettingsSnapshot(0)
    assert empty.settings is not PlatformSettingsSnapshot(0).settings
    assert parse(revision=0, settings={}) == empty
    assert not hasattr(empty, "__dict__")
    with pytest.raises(FrozenInstanceError):
        empty.revision = 1
    for revision in (True, False, 1.5, None, "1"):
        with pytest.raises(PlatformSettingsError):
            parse(revision=revision, settings={})
    for settings in (None, [], "{}", False):
        with pytest.raises(PlatformSettingsError):
            parse(revision=0, settings=settings)


async def test_null_reader_returns_independent_empty_documents() -> None:
    from muad_contracts.platform_settings import (
        NullPlatformSettingsClient,
        PlatformSettingsClient,
        PlatformSettingsSnapshot,
    )

    reader: PlatformSettingsClient = NullPlatformSettingsClient()
    first = await reader.fetch_snapshot(tenant_id="one", trace_id="trace")
    second = await reader.fetch_snapshot(tenant_id="two")
    assert first == second == PlatformSettingsSnapshot(revision=0)
    assert first is not second and first.settings is not second.settings
