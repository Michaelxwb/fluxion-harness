from datetime import UTC, datetime

from httpx import AsyncClient

from console_platform.conftest import TenantContext
from console_platform.overview_fixtures import overview_tenant as overview_tenant
from console_platform.overview_fixtures import seed_model, seed_run, seed_timezone

URL = "/api/v1/usage/summary"


async def test_long_ranges_keep_all_matching_requests(
    client: AsyncClient, overview_tenant: TenantContext
) -> None:
    await seed_timezone(overview_tenant, "Asia/Shanghai")
    for day in (datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 29, tzinfo=UTC)):
        await seed_model(overview_tenant, await seed_run(overview_tenant, created=day), inputs=750)

    params = {"start": "2026-09-01", "end": "2026-10-29", "band": 1}
    response = await client.get(URL, params=params)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert not data["sparse_days"]
    assert len(data["trend"]) == 59
    assert len(data["cells"]) == 59 * 24
    assert data["trend"][0]["requests"] == data["trend"][-1]["requests"] == 1
    assert data["bands"][1]["requests"] == 2

    results = await client.get("/api/v1/usage/results", params={"end": params["end"], "days": 59, "band": 1})
    assert results.status_code == 200, results.text
    assert results.json()["data"]["total"] == 2

    response = await client.get(URL, params={**params, "start": "2024-01-01"})
    assert response.status_code == 200, response.text
    sparse = response.json()["data"]
    assert sparse["sparse_days"]
    assert len(sparse["cells"]) == 2 * 24
    assert [row["slot"] for row in sparse["trend"]] == [params["start"], params["end"]]
    assert sparse["bands"] == data["bands"]


async def test_filtered_hour(client: AsyncClient, overview_tenant: TenantContext) -> None:
    tenant = overview_tenant
    await seed_timezone(tenant, "Asia/Shanghai")
    for count in (750, 749):
        await seed_model(tenant, await seed_run(tenant), inputs=count, outputs=21)
    params = {"start": "2026-10-11", "end": "2026-10-11", "slot": "2026-10-11 18", "band": 1}
    data = (await client.get(URL, params=params)).json()["data"]
    assert data["cells"][18]["known_total"] == 771
    assert data["trend"][18]["inputs"] == 750
    assert [b["requests"] for b in data["bands"]] == [0, 1, 0, 0, 0, 0, 0]
    assert (await client.get("/api/v1/usage/results", params=params)).json()["data"]["total"] == 1


async def test_dst_hours(client: AsyncClient, overview_tenant: TenantContext) -> None:
    await seed_timezone(overview_tenant, "America/New_York")
    for day, hour, expected in [("2026-11-01", 1, 2), ("2026-03-08", 2, 0)]:
        data = (await client.get(URL, params={"start": day, "end": day})).json()["data"]
        assert len(data["cells"][hour]["ranges"]) == expected


async def test_weighted_cache_and_partial_input(client: AsyncClient, overview_tenant: TenantContext) -> None:
    from muad_agent_runtime.infrastructure.models.runtime import ModelInvocationAudit
    from muad_console_platform.infrastructure.db import get_session_factory

    run = await seed_run(overview_tenant)
    async with get_session_factory()() as session:
        for attempt, (inputs, hits) in enumerate([(31, 0), (69, 30), (100, None), (None, None)]):
            session.add(
                ModelInvocationAudit(
                    tenant_id=overview_tenant.tenant_id,
                    run_id=run,
                    attempt=attempt,
                    model="test",
                    provider="test",
                    status="OK",
                    input_tokens=inputs,
                    cached_tokens=hits,
                )
            )
        await session.commit()
    params = {"start": "2026-10-10", "end": "2026-10-12"}
    data = (await client.get(URL, params=params)).json()["data"]
    cell = next(row for row in data["cells"] if row["requests"])
    assert (cell["inputs"], cell["cached"], cell["covered"], cell["missing_input"]) == (200, 30, 100, 1)
    assert sum(row["requests"] for row in data["bands"]) == 0
