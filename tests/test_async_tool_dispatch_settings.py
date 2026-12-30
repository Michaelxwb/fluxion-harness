"""B-07: startup configuration reaches the durable result dispatcher."""

import pytest
from muad_agent_worker.results.dispatcher import ResultDispatchPolicy
from muad_common import SharedSettings

pytestmark = pytest.mark.unit


def test_b07_dispatch_defaults_and_environment_reading(monkeypatch):
    settings = SharedSettings(_env_file=None)
    policy = ResultDispatchPolicy.from_settings(settings)
    assert policy.model_dump() == {
        "timeout_sec": 5,
        "lease_sec": 30,
        "poll_sec": 1,
        "batch_size": min(settings.async_tool_dispatch_batch_size, settings.worker_execution_concurrency,
                          settings.egress_http_max_connections),
        "retry_base_sec": 1,
        "retry_cap_sec": 30,
        "max_attempts": 20,
    }
    monkeypatch.setenv("ASYNC_TOOL_DISPATCH_MAX_ATTEMPTS", "7")
    monkeypatch.setenv("ASYNC_TOOL_DISPATCH_BATCH_SIZE", "3")
    configured = ResultDispatchPolicy.from_settings(SharedSettings(_env_file=None))
    assert configured.max_attempts == 7 and configured.batch_size == 3


@pytest.mark.parametrize("changes", [{"poll_sec": 0}, {"max_attempts": 0}, {"batch_size": 0}])
def test_b07_invalid_dispatch_policy_is_rejected(changes):
    with pytest.raises(ValueError):
        ResultDispatchPolicy(**changes)


@pytest.mark.parametrize(("batch", "slots", "http"), [(2, 6, 9), (9, 2, 6), (6, 9, 2)])
def test_result_dispatch_width_respects_each_limit(batch: int, slots: int, http: int) -> None:
    settings = SharedSettings(
        _env_file=None, async_tool_dispatch_batch_size=batch, worker_execution_concurrency=slots,
        egress_http_max_connections=http, egress_http_max_keepalive=1,
    )
    assert ResultDispatchPolicy.from_settings(settings).batch_size == 2
