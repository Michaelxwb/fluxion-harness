"""保护有界的容量预占操作，取消后回收迟到的授权。"""

import asyncio
from collections.abc import Awaitable, Callable


async def reserve_or_release[T](
    reserve: Awaitable[T], release: Callable[[T], Awaitable[None]],
) -> T:
    # 取消等待不能撤回已提交的 Lua / 控制面请求，必须先取得其结果。
    pending = asyncio.ensure_future(reserve)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError as cancelled:
        try:
            grant = await pending
        except Exception as exc:
            raise cancelled from exc
        await release(grant)
        raise
