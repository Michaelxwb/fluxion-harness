"""回归：调度受理冻结的模型池成员，revision 必须取**凭证版本**。

历史 bug：曾写入 `deployment.revision`，导致 worker 按 `credential.revision`
校验时永远不等 → 每个 AGENTIC 定时任务都 `MODEL_CREDENTIAL_CHANGED`。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from muad_console_platform.application.resolve_service import ScheduleResolveService
from muad_contracts.enums import ScheduleMode
from muad_contracts.resolve import ScheduleModelMaterials


class _FakeSession:
    def __init__(self, model: object) -> None:
        self._model = model

    async def scalar(self, *_args, **_kwargs):
        return self._model


class _FakeDeployments:
    def __init__(self, member: object, credential: object) -> None:
        self._member = member
        self._credential = credential

    async def list_members_with_credential_revision(
        self, tenant_id: str, model_id: uuid.UUID
    ):
        # 与真实仓储一致：一条 JOIN 同时给出成员与**凭证** revision（不是 deployment.revision）。
        return [(self._member, self._credential.revision)]

    async def find_execution_selection(self, tenant_id: str, model_id: uuid.UUID):
        return (self._member, self._credential)


class _FakeCredentials:
    def __init__(self, credential: object) -> None:
        self._credential = credential

    async def get_many(self, tenant_id: str, credential_ids: list[uuid.UUID]):
        return {i: self._credential for i in credential_ids if i == self._credential.id}


async def test_pool_member_revision_is_credential_revision() -> None:
    tenant = "tenant-x"
    model_id = uuid.uuid4()
    dep_id = uuid.uuid4()
    cred_id = uuid.uuid4()
    model = SimpleNamespace(
        id=model_id,
        revision=3,
        model_id="gpt-x",
        protocol="openai",
        params_json={"temperature": 0},
        enabled=True,
        is_deleted=False,
    )
    # deployment 行 revision=1，credential 行 revision=11（两表各自计数）。
    member = SimpleNamespace(
        id=dep_id, credential_id=cred_id, key="member-1", weight=1, revision=1
    )
    credential = SimpleNamespace(id=cred_id, revision=11, base_url="http://llm")

    service = ScheduleResolveService.__new__(ScheduleResolveService)
    service._session = _FakeSession(model)
    service._deployments = _FakeDeployments(member, credential)
    service._credentials = _FakeCredentials(credential)

    async def _no_summary(_tenant_id: str, _ref: object) -> None:
        return None

    service._summary_model = _no_summary  # type: ignore[method-assign]

    materials = await service._model_materials(
        tenant, model_id, mode=ScheduleMode.AGENTIC
    )

    assert isinstance(materials, ScheduleModelMaterials)
    assert len(materials.pool_members) == 1
    pooled = materials.pool_members[0]
    assert pooled["deployment_id"] == str(dep_id)
    assert pooled["credential_id"] == str(cred_id)
    # 关键断言：冻结的是凭证版本 11，而不是 deployment 的 revision 1。
    assert pooled["revision"] == 11
    assert materials.deployment_id == dep_id
