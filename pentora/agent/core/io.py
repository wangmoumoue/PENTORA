"""受控数据库线程与取消边界。所有正式 Agent 和共享运行时统一使用此实现。"""

import asyncio
from threading import Event


async def database_call(fn, *args):
    cancelled = Event()
    job = asyncio.create_task(asyncio.to_thread(fn, cancelled, *args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        cancelled.set()
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not job.cancelled():
            job.exception()
        raise
