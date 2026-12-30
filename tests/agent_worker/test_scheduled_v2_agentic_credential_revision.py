"""[FEAT-01] Worker 凭据版本冲突诊断：非密钥定位信息随错误上下文携带。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from muad_agent_worker.application.agentic.model import (
    CapacityModelPool,
    FrozenMember,
    ModelPoolError,
    ModelTarget,
)
from muad_agent_worker.infrastructure.console_credentials import (
    ConsoleCredentialClient,
    CredentialResolutionError,
)

SECRET = "sk-must-not-appear"


class _RejectingCredentials:
    def __init__(self, data: dict[str, object]) -> None:
        self._data = data

    async def resolve(self, **kwargs: object) -> object:
        raise CredentialResolutionError(
            "MODEL_CREDENTIAL_CHANGED",
            code="MODEL_CREDENTIAL_CHANGED",
            data={**self._data, "api_key": SECRET, "base_url": "https://secret.example"},
        )


async def test_console_credential_client_keeps_only_nonsecret_diagnostic_fields() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "code": "MODEL_CREDENTIAL_CHANGED",
                "data": {
                    "deployment_id": "dep-1",
                    "credential_id": "cred-1",
                    "expected_revision": 1,
                    "actual_revision": 2,
                    "api_key": SECRET,
                    "base_url": "https://secret.example",
                },
            },
        )

    client = ConsoleCredentialClient(
        "http://console.internal",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(CredentialResolutionError) as excinfo:
        await client.resolve(
            tenant_id="tenant",
            actor_user_id=uuid.uuid4(),
            execution_id=uuid.uuid4(),
            model_id=uuid.uuid4(),
            deployment_id=uuid.uuid4(),
            credential_id=uuid.uuid4(),
            expected_revision=1,
        )
    error = excinfo.value
    assert error.code == "MODEL_CREDENTIAL_CHANGED"
    assert error.data == {
        "deployment_id": "dep-1",
        "credential_id": "cred-1",
        "expected_revision": 1,
        "actual_revision": 2,
    }
    assert SECRET not in repr(error.data)


async def test_model_pool_error_carries_nonsecret_revision_context() -> None:
    deployment_id = uuid.uuid4()
    credential_id = uuid.uuid4()
    pool = CapacityModelPool(
        capacity=object(),  # type: ignore[arg-type]
        credentials=_RejectingCredentials({"actual_revision": 4}),  # type: ignore[arg-type]
        tenant_id="tenant",
        actor_user_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        deadline_at=datetime.now(UTC) + timedelta(minutes=1),
        http_client=object(),  # type: ignore[arg-type]
    )
    target = ModelTarget(
        model_id=uuid.uuid4(),
        model_name="gpt-4o-mini",
        protocol="OPENAI",
        params={},
        members=(
            FrozenMember(
                deployment_id=deployment_id,
                credential_id=credential_id,
                revision=2,
            ),
        ),
    )
    with pytest.raises(ModelPoolError) as excinfo:
        await pool.resolve(target, target.members[0])
    error = excinfo.value
    assert error.code == "MODEL_CREDENTIAL_CHANGED"
    assert error.context["deployment_id"] == str(deployment_id)
    assert error.context["credential_id"] == str(credential_id)
    assert error.context["expected_revision"] == 2
    assert error.context["actual_revision"] == 4
    assert SECRET not in str(error)
    assert "secret.example" not in str(error)
