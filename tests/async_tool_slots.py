"""测试专用的已领片段，走与续跑相同的占槽和回收入口。"""

from collections.abc import Awaitable, Callable
from uuid import UUID

from muad_agent_runtime.application.async_tools.supervisor import ClaimedExecution, ExecutionSupervisor


async def occupy_slot(
    supervisor: ExecutionSupervisor, run_id: UUID, execute: Callable[[], Awaitable[object]],
) -> bool:
    async def claim(excluded: frozenset[UUID]) -> ClaimedExecution | None:
        return None if run_id in excluded else ClaimedExecution(run_id, 1, execute)

    return await supervisor.claim_and_submit(claim)
