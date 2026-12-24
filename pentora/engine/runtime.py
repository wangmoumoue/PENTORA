"""每个批次独占一个事件循环。循环内的状态变更不跨越 await。"""

import asyncio
from dataclasses import dataclass, field
from threading import Event, Thread
from time import monotonic

from .models import AuthorizationRevoked, CheckResult, Components, EngineConfig, EngineEvent, EngineResult, PlanDecision


def _loop_error(exc):
    name = type(exc).__name__
    if name == "LLMError":
        return "llm_" + str(getattr(exc, "code", "unknown"))
    if name == "MaterialError":
        return "material_" + str(getattr(exc, "code", "unknown"))
    if name in ("TimeoutError", "asyncio.TimeoutError"):
        return "timeout"
    if name == "AuthorizationRevoked":
        return "authorization_revoked"
    if name == "Conflict":
        return "conflict"
    if name == "RuleError":
        return "rule_error"
    if name == "RuntimeError":
        return "runtime"
    return "loop_failed"


@dataclass
class WorkExecution:
    work_id: int
    handle: asyncio.Task
    started: float = field(default_factory=monotonic)
    cancel_reason: str = ""
    result: CheckResult | None = None
    ended: bool = False
    parked: bool = False
    paused_at: float | None = None
    suspended: float = 0

    def deadline(self, seconds, task_deadline):
        end = self.started + self.suspended + seconds
        if monotonic() >= end:
            raise TimeoutError("document work expired")
        return min(end, task_deadline) if task_deadline is not None else end


class EngineRuntime:
    def __init__(self, task_id: int, run_id: int, config: EngineConfig,
                 agents: Components | None, authorize=None):
        self.task_id = task_id
        self.run_id = run_id
        self.config = config
        self.agents = agents
        self.authorize = authorize
        self.waiting_for_wake = False
        self.admission_lock = asyncio.Lock()
        self.generation = 0
        self.deadline = None
        self.thread = Thread(target=self._run, name=f"pentora-engine-{run_id}", daemon=True)
        self.ready = Event()
        self.abort_start = Event()
        self.loop = None
        self.state = "starting"
        self.error = ""
        self.result = None
        self.loop_handles = []
        self.active_work = {}
        self.completed = 0
        self.records = 0
        self.planning = False
        self.committed = False
        self.timeout_handle = None
        self.outcome = None
        self.event_queue = asyncio.Queue()
        self.jobs = asyncio.Queue()
        self.gate = asyncio.Event()
        self.ending = asyncio.Event()
        self.paused = Event()
        self.pause_requested = Event()

    def _run(self):
        try:
            asyncio.run(self._serve())
        except BaseException:
            self.outcome = "failed"
            self.error = "runtime_failed"
        finally:
            # asyncio.run 已等待子任务和执行资源退出，再公开终态。
            self.state = self.outcome or "failed"
            self.result = EngineResult(self.run_id, self.state, self.completed, self.records,
                                       self.error, self.agents is not None)
            self.ready.set()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        try:
            self._spawn(self._planner, "planner")
            for index in range(self.config.workers):
                self._spawn(self._worker, f"worker-{index}")
            self.state = "running"
            self.ready.set()
            if self.abort_start.is_set():
                self.finish("failed")
            await self.ending.wait()
        finally:
            for work in self.active_work.values():
                work.cancel_reason = self.outcome or "failed"
            pending = {handle for handle in self.loop_handles if not handle.done()}
            for handle in pending:
                handle.cancel()
            await asyncio.gather(*self.loop_handles, return_exceptions=True)
            for handle in self.loop_handles:
                if not handle.cancelled() and handle.exception() is not None:
                    # 区分原始执行异常与收到退出信号后清理资源的异常。
                    self.error = "cleanup_failed" if handle in pending else _loop_error(handle.exception())
                    self.outcome = "failed"
                    if handle in pending:
                        break

    def _spawn(self, method, name):
        handle = asyncio.create_task(method(), name=name)
        self.loop_handles.append(handle)
        handle.add_done_callback(self._ended)

    def _ended(self, handle):
        if self.ending.is_set():
            return
        if handle.cancelled():
            self.error = "cancelled"
        else:
            try:
                exc = handle.exception()
            except asyncio.CancelledError:
                exc = None
            self.error = _loop_error(exc if exc is not None else RuntimeError("loop exited"))
        self.finish("failed")

    def finish(self, outcome):
        if self.ending.is_set():
            return
        self.outcome = outcome
        self.state = "stopping"
        self.gate.clear()
        self.ending.set()

    def activate(self, remaining=None, sampled_at=None):
        # 仅执行任务层提交后的剩余时长，暂停与补偿不独立推算预算。
        if self.timeout_handle:
            self.timeout_handle.cancel()
            self.timeout_handle = None
        if self.state != "running":
            return
        self.deadline = None
        if remaining is not None:
            origin = monotonic() if sampled_at is None else sampled_at
            self.deadline = origin + remaining
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                self.finish("timeout")
                return
            self.timeout_handle = self.loop.call_later(remaining, self.finish, "timeout")
        if self.committed and self.agents and self.agents.multi_round and self.waiting_for_wake:
            if self.event_queue.empty():
                self.event_queue.put_nowait(EngineEvent(self.run_id, "wake"))
        if not self.committed:
            self.event_queue.put_nowait(EngineEvent(self.run_id, "start"))
            self.committed = True
        self.gate.set()

    def pause(self):
        if self.state != "running":
            return
        self.generation += 1
        self.state = "pausing"
        self.gate.clear()
        self.pause_requested.set()
        self._check_pause()

    def _check_pause(self):
        if self.state == "pausing" and not self.planning and all(w.parked for w in self.active_work.values()):
            if self.timeout_handle:
                self.timeout_handle.cancel()
            # 仅确认停靠后停止计费，申请暂停和等待在途结果仍然计费。
            now = monotonic()
            for work in self.active_work.values():
                if work.paused_at is None:
                    work.paused_at = now
            self.state = "paused"
            self.paused.set()

    def resume(self):
        if self.state in ("paused", "pausing"):
            self.pause_requested.clear()
            self.paused.clear()
            self.state = "running"

    def wake(self):
        if (self.state != "running" or not self.gate.is_set() or not self.waiting_for_wake
                or not self.committed or self.agents is None):
            return False
        if self.event_queue.empty():
            self.event_queue.put_nowait(EngineEvent(self.run_id, "wake"))
        return True

    def _check_end(self):
        # 即使组件自行消化取消，已结束的运行也不能重新等待入口。
        if self.ending.is_set():
            raise asyncio.CancelledError
        if self.gate.is_set() and self.deadline is not None and monotonic() >= self.deadline:
            self.finish("timeout")
            raise asyncio.CancelledError

    async def _admit(self, *, verify=False, work=None):
        while True:
            self._check_end()
            if work is not None and not self.gate.is_set():
                # 此时没有在途请求或事务。保留队列计数、槽位及会话。
                work.parked = True
                self._check_pause()
            await self.gate.wait()
            self._check_end()
            if not self.gate.is_set():
                continue
            if work is not None:
                if work.paused_at is not None:
                    work.suspended += monotonic() - work.paused_at
                    work.paused_at = None
                work.parked = False
            if verify and self.authorize is not None:
                generation = self.generation
                try:
                    allowed = await asyncio.to_thread(self.authorize)
                except Exception:
                    self.error = "authorization_unavailable"
                    self.finish("failed")
                    raise asyncio.CancelledError
                self._check_end()
                if generation != self.generation or not self.gate.is_set():
                    continue
                if allowed is not True:
                    self.error = "authorization_revoked"
                    self.finish("stopped")
                    raise asyncio.CancelledError
            return self.deadline

    async def _planner(self):
        if self.agents is None:
            # 应用未注入组件时只等待关闭，绝不构造测试替身。
            await self.ending.wait()
            return
        goals = None
        published = set()
        last_round = last_receipt = 0
        while not self.ending.is_set():
            event = await self.event_queue.get()
            self.waiting_for_wake = False
            if goals is None:
                await self._admit(verify=True)
                self.planning = True
                try:
                    goals = await self.agents.goals.goals()
                finally:
                    self.planning = False
                    self._check_pause()
            await self._admit(verify=True)
            self.planning = True
            try:
                batch = await self.agents.planner.plan(event, goals)
                self._check_end()
            except AuthorizationRevoked:
                self.error = "authorization_revoked"
                self.finish("stopped")
                return
            finally:
                self.planning = False
                self._check_pause()
            if self.agents.multi_round:
                if (not isinstance(batch, PlanDecision) or batch.run_id != self.run_id
                        or batch.round_no < last_round or batch.round_no > last_round+1
                        or (batch.round_no == last_round and (
                            batch.receipt_id != last_receipt or batch.kind not in ("wait", "retry")))):
                    raise ValueError("invalid planning receipt")
                last_round, last_receipt = batch.round_no, batch.receipt_id
                if batch.kind in ("wait", "retry"):
                    self.waiting_for_wake = True
                    # 超时与外部信号合并，只保留一个待消费事件。
                    try:
                        async with asyncio.timeout(batch.delay_seconds):
                            event = await self.event_queue.get()
                    except TimeoutError:
                        event = EngineEvent(self.run_id, "recheck")
                    self.waiting_for_wake = False
                    if self.event_queue.empty():
                        self.event_queue.put_nowait(event)
                    continue
                if batch.kind == "review":
                    self.error = "planning_review"
                    self.finish("failed")
                    return
                await self._admit(verify=True)
                if batch.kind == "finish":
                    if self.active_work or not self.jobs.empty():
                        raise ValueError("unfinished work")
                    self.finish("completed")
                    return
                if published.intersection(batch.work_ids):
                    raise ValueError("duplicate batch")
                published.update(batch.work_ids)
                batch = batch.work_ids
            if batch is None:
                self.waiting_for_wake = True
                continue
            if (not isinstance(batch, tuple) or any(type(i) is not int or i <= 0 for i in batch)
                    or len(set(batch)) != len(batch)):
                raise ValueError("invalid simulated batch")
            await self._admit()
            for work_id in batch:
                self.jobs.put_nowait(work_id)
            await self.jobs.join()
            if self.agents.multi_round:
                self.event_queue.put_nowait(EngineEvent(self.run_id, "batch_finished"))
                continue
            await self._admit()
            self.finish("completed")
            return

    async def _worker(self):
        while not self.ending.is_set():
            work_id = await self.jobs.get()
            # 按取出顺序做短授权检查，避免多个慢查询改变准入顺序。
            async with self.admission_lock:
                await self._admit(verify=True)
            work = WorkExecution(work_id, asyncio.current_task())
            self.active_work[work_id] = work
            try:
                if self.agents.document_checkpoints:
                    async def checkpoint(work_seconds):
                        task_deadline = await self._admit(verify=True, work=work)
                        return work.deadline(work_seconds, task_deadline)
                    result = await self.agents.worker.check_with_control(work_id, checkpoint)
                else:
                    result = await self.agents.worker.check(work_id)
                self._check_end()
                if (not isinstance(result, CheckResult) or result.source != "mock"
                        or type(result.work_id) is not int or result.work_id != work_id
                        or type(result.records) is not int or result.records < 0):
                    raise ValueError("invalid simulated result")
                if not self.ending.is_set():
                    work.result = result
                    self.records += result.records
                    self.completed += 1
            except AuthorizationRevoked:
                self.error = "authorization_revoked"
                self.finish("stopped")
                return
            finally:
                work.ended = True
                del self.active_work[work_id]
                self._check_pause()
            # 失败或取消不能让 join 把未完成的批次判定为成功。
            self.jobs.task_done()
            # 即使模拟组件立即返回，也给暂停、超时和其他工作循环调度机会。
            await asyncio.sleep(0)
