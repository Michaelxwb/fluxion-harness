import uuid
from datetime import timedelta

from httpx import AsyncClient

from console_platform.conftest import TenantContext
from console_platform.overview_fixtures import (
    NOW,
    _seed_agent,
    _seed_platform_user,
    seed_model,
    seed_run,
    seed_timezone,
)
from console_platform.overview_fixtures import overview_tenant as overview_tenant

URL = "/api/v1/usage/results?start=2026-10-10&end=2026-10-12"


async def test_usage_filters_combine_before_pagination(
    client: AsyncClient, overview_tenant: TenantContext
) -> None:
    tenant = overview_tenant
    await seed_timezone(tenant, "Asia/Shanghai")
    user = await _seed_platform_user(tenant, display_name="Usage Operator")
    agent = await _seed_agent(tenant, name="Usage Agent")
    matching = await seed_run(tenant, user=user, agent=agent)
    later = await seed_run(tenant, user=user, agent=agent, created=NOW + timedelta(hours=1))
    other_user = await seed_run(tenant, agent=agent)
    other_agent = await seed_run(tenant, user=user)
    other_band = await seed_run(tenant, user=user, agent=agent)
    other_date = await seed_run(tenant, user=user, agent=agent, created=NOW - timedelta(days=2))
    for run, inputs in (
        (matching, 750),
        (later, 750),
        (other_user, 750),
        (other_agent, 750),
        (other_band, 15000),
        (other_date, 750),
    ):
        await seed_model(tenant, run, inputs=inputs)

    url = "/api/v1/usage/results"
    filters = dict(
        start="2026-10-11", end="2026-10-11", user_keyword=" operator ", agent_keyword="usage ag", band=1
    )
    response = await client.get(url, params=filters)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 2
    assert data["page_size"] == 50
    assert [item["run_id"] for item in data["items"]] == [str(later), str(matching)]
    response = await client.get(url, params={**filters, "dimension": "agent", "page_size": 100})
    assert response.status_code == 200, response.text
    assert [(row["group_id"], row["requests"]) for row in response.json()["data"]["items"]] == [
        (str(agent), 2)
    ]
    response = await client.get(url, params={**filters, "page_size": 200})
    assert response.status_code == 422
    response = await client.get("/api/v1/usage/summary", params=filters)
    assert response.status_code == 200, response.text
    summary = response.json()["data"]
    assert [row["requests"] for row in summary["bands"]] == [0, 2, 0, 0, 0, 0, 0]
    assert sum(row["requests"] for row in summary["trend"]) == data["total"]
    assert sum(row["requests"] for row in summary["cells"]) == data["total"]
    expected_inputs = sum(row["inputs"] for row in data["items"])
    assert sum(row.get("inputs", 0) for row in summary["trend"]) == expected_inputs

    # Each heatmap slot refines only the matching global requests.
    for slot, expected in (
        ("2026-10-11 18", [str(matching)]),
        ("2026-10-11 19", [str(later)]),
        ("2026-10-11 20", []),
        ("2026-10-09 18", []),
    ):
        response = await client.get(url, params={**filters, "slot": slot})
        assert response.status_code == 200, response.text
        details = response.json()["data"]
        assert details["total"] == len(expected)
        assert [row["run_id"] for row in details["items"]] == expected


async def test_input_bands_and_groups(client: AsyncClient, overview_tenant: TenantContext) -> None:
    tenant = overview_tenant
    user = uuid.uuid4()
    for index, count in enumerate([749, 750, 3000, 7500, 15000, 35000, 75000]):
        run = await seed_run(tenant, user=user)
        await seed_model(tenant, run, inputs=count, outputs=None if index else 50000)
        response = await client.get(f"{URL}&q={run.hex}")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["items"][0]["band"] == index
    await seed_run(tenant, user=user)
    for dimension in ("user", "agent", "skill"):
        data = (await client.get(f"{URL}&dimension={dimension}")).json()["data"]
        assert data["total"] == {"user": 1, "agent": 8, "skill": 0}[dimension]
    response = await client.get(f"{URL}&group=user&group_id={user}&page=2&page_size=5")
    assert len(response.json()["data"]["items"]) == 3


async def test_multiple_skills(client: AsyncClient, overview_tenant: TenantContext) -> None:
    from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, RunRecord, ToolCallAudit
    from muad_console_platform.infrastructure.db import get_session_factory

    from console_platform.overview_fixtures import NOW, _seed_skill

    tenant = overview_tenant
    run = await seed_run(tenant)
    await seed_model(tenant, run, inputs=5000, outputs=50000)
    first, second = await _seed_skill(tenant), await _seed_skill(tenant)
    async with get_session_factory()() as session:
        record = await session.get(RunRecord, run)
        assert record
        for seq, skill in enumerate((first, first, second), 1):
            session.add(
                CanonicalEvent(
                    tenant_id=tenant.tenant_id,
                    run_id=run,
                    conversation_id=record.conversation_id,
                    seq=seq,
                    event_type="TOOL_CALL_STARTED",
                    payload_json={"skill_id": str(skill), "tool_call_id": str(seq)},
                )
            )
            session.add(
                ToolCallAudit(
                    tenant_id=tenant.tenant_id,
                    run_id=run,
                    conversation_id=record.conversation_id,
                    tool_call_id=str(seq),
                    tool_name="execute",
                    tool_kind="SKILL",
                    status="OK",
                    start_time=NOW,
                    prepared_args_hash="test",
                    execution_status="COMPLETED",
                )
            )
        await session.commit()
    groups = (await client.get(URL + "&dimension=skill")).json()["data"]
    assert groups["total"] == 2
    assert all(row["inputs"] == 5000 for row in groups["items"])
    assert (await client.get(URL)).json()["data"]["total"] == 1
