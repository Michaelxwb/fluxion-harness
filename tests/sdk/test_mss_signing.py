import pytest
from muad_platform_sdk.adapter.mss_signing import login_authorization


def test_mssw_login_signing_removes_service_prefix() -> None:
    prefixed_url = "https://mssw.example/mss-auth-acl-service/v1/certification/login_agent"
    normalized_url = "https://mssw.example/v1/certification/login_agent"

    mssw = login_authorization(
        prefixed_url,
        "ak-test",
        "sk-test",
        1_700_000_000,
        '{"agent":"test"}',
        branch_tag="MSSW-ADAPTER",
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
        branch_tag="MSSP-ADAPTER",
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
    url = f"https://mssw.example{path}?b=2&a=1"
    fixture = ("ak-test", "sk-test", 1_700_000_000, '{"agent":"test"}')

    signature = login_authorization(url, *fixture, branch_tag="MSSW-ADAPTER", sign_path=path)

    assert signature == login_authorization(url, *fixture, branch_tag="MSSP-ADAPTER")
    assert signature != login_authorization(url, *fixture, branch_tag="MSSW-ADAPTER")
    assert signature != login_authorization(url.split("?")[0], *fixture, sign_path=path)
