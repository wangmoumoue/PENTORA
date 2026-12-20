"""仅测试使用的可控本地组件，无外部模型和工具。"""

import asyncio
from threading import Event

from pentora.engine import CheckResult, Components


class MockGoalsAgent:
    def __init__(self, fail=False):
        self.fail = fail

    async def goals(self):
        if self.fail:
            raise RuntimeError("PRIVATE_GOAL")
        return ("模拟文档核对",)


class MockPlannerAgent:
    def __init__(self, batch=(1, 2), *, wait=False, fail=False):
        self.batch = batch
        self.wait = wait
        self.fail = fail
        self.entered = Event()
        self.events = []

    async def plan(self, event, goals):
        assert goals == ("模拟文档核对",)
        self.events.append(event.kind)
        self.entered.set()
        if self.fail:
            raise RuntimeError("PRIVATE_PLAN")
        if self.wait and event.kind == "start":
            return None
        return self.batch


class MockWorkerAgent:
    def __init__(self, *, block=False, threshold=1, fail=False, slow_cancel=False):
        self.threshold = threshold
        self.entered = Event()
        self.cancelled = Event()
        self.release = asyncio.Event()
        if not block:
            self.release.set()
        self.fail = fail
        self.slow_cancel = slow_cancel
        self.active = self.peak = 0
        self.seen = []

    async def process(self, work_id):
        document = ({"id": work_id}, {"id": None})
        return CheckResult(work_id, sum(row["id"] is not None for row in document))

    async def check(self, work_id):
        self.loop = asyncio.get_running_loop()
        self.seen.append(work_id)
        self.active += 1
        self.peak = max(self.active, self.peak)
        if self.active == self.threshold:
            self.entered.set()
        try:
            await self.release.wait()
            if self.fail:
                raise RuntimeError("PRIVATE_CHECK")
            return await self.process(work_id)
        except asyncio.CancelledError:
            self.cancelled.set()
            if self.slow_cancel:
                await self.release.wait()
            raise
        finally:
            self.active -= 1

    def unblock(self):
        self.loop.call_soon_threadsafe(self.release.set)


def scenario(*, goals=None, planner=None, worker=None):
    return Components(goals or MockGoalsAgent(), planner or MockPlannerAgent(),
                      worker or MockWorkerAgent())
