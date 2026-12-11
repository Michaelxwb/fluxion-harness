import pytest
from muad_platform_sdk.adapter.mss_signing import login_authorization


def test_mssw_login_uses_explicit_sign_path() -> None:
    prefixed_url = "https://mssw.example/mss-auth-acl-service/v1/certification/login_agent"
    normalized_url = "https://mssw.example/v1/certification/login_agent"

    mssw = login_authorization(
        prefixed_url,
        "ak-test",
        "sk-test",
        1_700_000_000,
        '{"agent":"test"}',
        sign_path="/v1/certification/login_agent",
    )
    normalized = login_authorization(
        normalized_url,
        "ak-test",
        "sk-test",
        1_700_000_000,
        '{"agent":"test"}',
    )

    assert mssw == normalized


def test_mssp_login_signing_keeps_service_prefix() -> None:
    prefixed_url = "https://mssp.example/mss-auth-acl-service/v1/certification/login_agent"
    normalized_url = "https://mssp.example/v1/certification/login_agent"

    mssp = login_authorization(
        prefixed_url,
        "ak-test",
        "sk-test",
        1_700_000_000,
    )
    normalized = login_authorization(
        normalized_url,
        "ak-test",
        "sk-test",
        1_700_000_000,
    )

    assert mssp != normalized


@pytest.mark.unit
def test_explicit_sign_path_keeps_prefix_and_request_query() -> None:
    path = "/mss-auth-acl-service/v1/certification/login_agent"
    url = f"https://mssw.example/gateway{path}?b=2&a=1"
    fixture = ("ak-test", "sk-test", 1_700_000_000, '{"agent":"test"}')

    signature = login_authorization(url, *fixture, sign_path=path)

    assert signature == login_authorization(f"https://mssw.example{path}?b=2&a=1", *fixture)
    assert signature != login_authorization(url, *fixture)
    assert signature != login_authorization(url.split("?")[0], *fixture, sign_path=path)
