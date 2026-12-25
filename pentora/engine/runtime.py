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
        self.artex_wake = asyncio.Event()
        self.artex_goals_ready = None
        self.artex_claiming = 0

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
        self.artex_goals_ready = asyncio.Event()
        try:
            if self.agents is not None and getattr(self.agents, "artex", False):
                if getattr(self.agents, "goals", None) is None:
                    self.artex_goals_ready.set()
                self._spawn(self._artex_planner, "artex-planner")
                for index in range(self.config.workers):
                    self._spawn(lambda index=index: self._artex_worker(index), f"artex-worker-{index}")
                self._spawn(self._artex_sweeper, "artex-claim-sweeper")
            else:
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
        if (self.state == "pausing" and not self.planning and not self.artex_claiming
                and all(w.parked for w in self.active_work.values())):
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

    def cancel_work(self, intent_id: int, reason: str = "worker_killed"):
        """取消单个运行中的 Worker；返回是否找到活动工作。"""
        work = self.active_work.get(intent_id)
        if work is None or work.ended:
            return False
        work.cancel_reason = "worker_killed"
        work.kill_reason = reason
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(work.handle.cancel)
            return True
        return False

    def external_event(self, kind: str = "recheck", detail: str = ""):
        """线程安全地向当前运行投递外部事件（MainAgent/人工操作使用）。"""
        if self.loop and not self.loop.is_closed() and not self.ending.is_set():
            def put():
                if not self.ending.is_set():
                    self.event_queue.put_nowait(EngineEvent(self.run_id, kind, detail=detail))
            self.loop.call_soon_threadsafe(put)
            return True
        return False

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

    async def _artex_claim(self, repo, owner):
        """把同步 claim 包成可取消等待；取消时等待 claim 结果并回滚已创建的认领。"""
        job = asyncio.create_task(asyncio.to_thread(repo.claim_next, owner))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            # 数据库 claim 可能已经提交，必须等它返回后再结算，不能留下 running/token。
            while not job.done():
                try:
                    await asyncio.shield(job)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            item = None
            if not job.cancelled():
                try:
                    item = job.result()
                except Exception:
                    item = None
            if item is not None:
                try:
                    await asyncio.to_thread(repo.settle, item.intent_id, item.token,
                                            "stopped", "claim_cancelled")
                except Exception:
                    pass
            raise

    async def _artex_planner(self):
        """Engine 持有的 Planner 循环；PlannerAgent 只做单轮。"""
        if self.agents is None:
            await self.ending.wait()
            return
        planner = self.agents.planner
        planner.wake_callback = self.artex_wake.set
        repo = planner.repository
        goals_ready = getattr(self.agents, "goals", None) is None
        try:
            if goals_ready and self.artex_goals_ready is not None:
                self.artex_goals_ready.set()
            event = await self.event_queue.get()
            while not self.ending.is_set():
                await self._admit(verify=True)
                if not goals_ready:
                    self.planning = True
                    try:
                        goal_ids = await self.agents.goals.decompose()
                    finally:
                        self.planning = False
                        self._check_pause()
                    if not goal_ids:
                        self.error = getattr(self.agents.goals, "error", "") or "goals_empty"
                        self.finish("failed")
                        return
                    # GoalAgent 可能新增操作约束：重新加载运行时约束后再放行 Planner/Worker。
                    self._sync_goal_constraints(repo)
                    if getattr(self.agents.goals, "degraded", False):
                        # 无模型兜底：先等待暂停/授权状态；恢复后仍无模型再进入可恢复中断。
                        await self._admit(verify=True)
                        self.error = "goal_model_unavailable"
                        self.finish("interrupted")
                        return
                    if self.artex_goals_ready is not None:
                        self.artex_goals_ready.set()
                    goals_ready = True
                    # GoalAgent 执行期间可能已收到暂停请求；进入 Planner 前必须重新等待准入，
                    # 否则已确认 paused 的 Engine 仍会发起 Planner 模型调用并写入 Intent。
                    await self._admit(verify=True)
                # 从进度查询、事件聚合到 plan_round 都属于规划临界区。
                self.planning = True
                # 相同规划输入且处于 stalled：等待事件或 next_check_at，避免空转消耗模型预算。
                try:
                    progress = await asyncio.to_thread(repo.get_planner_progress)
                    if (progress and progress.get("state") in ("stalled", "retrying", "waiting")
                            and event.kind in ("recheck", "planning_recovery")):
                        fp = await asyncio.to_thread(repo.planning_fingerprint)
                        if progress.get("fingerprint") == fp:
                            has_active = (await asyncio.to_thread(repo.has_ready_work)
                                          or await asyncio.to_thread(repo.has_running_work))
                            timeout = 0.5
                            if not has_active:
                                from datetime import datetime, timezone
                                raw = progress.get("next_check_at")
                                due = datetime.fromisoformat(raw) if raw else None
                                if due is None:
                                    timeout = 0.5
                                else:
                                    if due.tzinfo is None:
                                        due = due.replace(tzinfo=timezone.utc)
                                    timeout = max(0.0, (due - datetime.now(timezone.utc)).total_seconds())
                            if timeout > 0:
                                try:
                                    event = await asyncio.wait_for(self.event_queue.get(),
                                                                   timeout=min(timeout, 0.5))
                                except TimeoutError:
                                    event = EngineEvent(self.run_id, "recheck")
                                    self.planning = False
                                    self._check_pause()
                                    continue
                except Exception:
                    # 进度读取失败不能阻断正常规划；回到原有 Planner 路径。
                    pass
                # 聚合同一时刻到达的多个 Worker 结果，避免重复唤醒重复规划。
                events = [event]
                await asyncio.sleep(0)
                while not self.event_queue.empty():
                    try:
                        events.append(self.event_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                self.planning = True
                try:
                    if await asyncio.to_thread(repo.goals_met):
                        self.finish("completed")
                        return
                    from pentora.agent.artex.models import TriggerEvent
                    triggers = tuple(TriggerEvent(
                        e.kind, intent_id=e.work_id, detail=e.detail, evidence_id=e.evidence_id,
                        write_counts=getattr(e, "write_counts", {}) or {},
                        observations=getattr(e, "observations", 0),
                        fact_ids=tuple(getattr(e, "fact_ids", ()))) for e in events)
                    result = await planner.plan_round(triggers)
                finally:
                    self.planning = False
                    self._check_pause()
                if result.kind == "no_progress":
                    if (await asyncio.to_thread(repo.has_ready_work)
                            or await asyncio.to_thread(repo.has_running_work)):
                        # Planner 暂时没有新动作，但仍有可执行/运行中工作：不能失败。
                        self.artex_wake.set()
                        try:
                            event = await asyncio.wait_for(self.event_queue.get(), timeout=0.2)
                        except TimeoutError:
                            event = EngineEvent(self.run_id, "recheck")
                        continue
                    # 连续无进展由持久化 planner_progress.failures 判定；达到阈值时 Planner 返回 review。
                    event = EngineEvent(self.run_id, "planning_recovery")
                    continue
                if result.kind == "review":
                    self.error = result.reason_code or "planning_review"
                    # 人工复核不是任务失败：映射为 interrupted（任务状态 paused），允许人工 resume。
                    self.finish("interrupted")
                    return
                if result.kind == "wait":
                    self.artex_wake.set()
                    self.waiting_for_wake = True
                    try:
                        if result.prerequisite_ids:
                            while not self.ending.is_set():
                                if await asyncio.to_thread(repo.wait_satisfied, result.prerequisite_ids):
                                    event = EngineEvent(self.run_id, "recheck")
                                    break
                                try:
                                    event = await asyncio.wait_for(
                                        self.event_queue.get(), timeout=max(result.delay_seconds, 0.1))
                                    break
                                except TimeoutError:
                                    event = EngineEvent(self.run_id, "recheck")
                                    break
                        else:
                            try:
                                event = await asyncio.wait_for(
                                    self.event_queue.get(), timeout=max(result.delay_seconds, 0.1))
                            except TimeoutError:
                                event = EngineEvent(self.run_id, "recheck")
                    finally:
                        self.waiting_for_wake = False
                    continue
                # progress：依据实际数据库状态决定是否回 Planner。
                self.artex_wake.set()
                if await asyncio.to_thread(repo.goals_met):
                    self.finish("completed")
                    return
                if not await asyncio.to_thread(repo.has_work):
                    event = EngineEvent(self.run_id, "recheck")
                    continue
                # 已有 Worker 在运行：等待 Worker 结果事件，不短周期打扰 Planner。
                event = await self.event_queue.get()
        except AuthorizationRevoked:
            self.error = "authorization_revoked"
            self.finish("stopped")
            return
        except Exception as exc:
            from pentora.agent.artex.goals import GoalProviderUnavailable
            if isinstance(exc, GoalProviderUnavailable):
                # 无可用模型：保持任务可恢复，等待配置模型后 Resume，而不是 loop_failed。
                self.error = "goal_model_unavailable"
                self.finish("interrupted")
                return
            raise

    async def _artex_sweeper(self):
        """独立周期回收过期 claim，不依赖下一次 claim 才清理。"""
        repo = self.agents.planner.repository
        while not self.ending.is_set():
            try:
                count = await asyncio.to_thread(repo.sweep_expired_claims)
                if count:
                    self.artex_wake.set()
                    self.event_queue.put_nowait(EngineEvent(self.run_id, "recheck"))
            except Exception:
                pass
            try:
                await asyncio.wait_for(self.ending.wait(), timeout=2.0)
            except TimeoutError:
                pass

    def _sync_goal_constraints(self, repo):
        """GoalAgent 写入约束后同步当前 RuntimeConfig，保持授权一致性检查成立。"""
        target = getattr(self.agents, "runtime_config", None)
        if target is not None:
            target.constraints = repo.constraint_pairs()

    async def _artex_worker(self, index):
        if self.agents is None:
            await self.ending.wait()
            return
        planner = self.agents.planner
        repo = planner.repository
        owner = f"artex-worker-{index}"
        # 目标分解、约束写入与 RuntimeConfig 同步完成之前，Worker 不得领取工作。
        if self.artex_goals_ready is not None:
            await self.artex_goals_ready.wait()
        while not self.ending.is_set():
            # 先经过运行准入（暂停/授权/截止时间），再修改数据库 Intent 状态。
            await self._admit(verify=True)
            work = None
            item = None
            self.artex_claiming += 1
            try:
                item = await self._artex_claim(repo, owner)
                if item is None:
                    self.artex_wake.clear()
                    item = await self._artex_claim(repo, owner)
                if item is not None:
                    work = WorkExecution(item.intent_id, asyncio.current_task())
                    self.active_work[item.intent_id] = work
            finally:
                self.artex_claiming -= 1
                self._check_pause()
            if item is None:
                delay = await asyncio.to_thread(repo.next_work_delay)
                try:
                    if delay is None:
                        await self.artex_wake.wait()
                    else:
                        # 定时 Intent 没有外部事件也会到点自唤醒，避免 has_work 与 claim 之间漏调度。
                        await asyncio.wait_for(self.artex_wake.wait(),
                                               timeout=max(0.05, min(delay, 5.0)))
                except TimeoutError:
                    pass
                continue
            stop_beat = asyncio.Event()
            worker_task = asyncio.current_task()

            async def heartbeat():
                while not stop_beat.is_set():
                    await asyncio.sleep(2)
                    try:
                        ok = await asyncio.to_thread(repo.heartbeat, item.intent_id, item.token, item.owner)
                    except Exception:
                        work.cancel_reason = "heartbeat_failed"
                        worker_task.cancel()
                        return
                    if not ok:
                        work.cancel_reason = "claim_lost"
                        worker_task.cancel()
                        return

            beat = asyncio.create_task(heartbeat())
            result = None
            interrupted = {}
            final_detail = None
            try:
                await self._admit(verify=True, work=work)
                result = await self.agents.worker.execute(item)
                if result.state == "done":
                    self.completed += 1
                if result is not None:
                    writes = getattr(result, "write_counts", {}) or {}
                    written = sum(int(writes.get(k, 0) or 0)
                                  for k in ("facts", "findings", "assets"))
                    if written:
                        self.records += written
                    elif result.state == "done":
                        self.records += 1
            except asyncio.CancelledError:
                if work.cancel_reason == "heartbeat_failed":
                    try:
                        settled = await asyncio.to_thread(
                            repo.settle, item.intent_id, item.token, "blocked", "heartbeat_failed")
                    except Exception:
                        settled = False
                    if not settled:
                        if not await asyncio.to_thread(repo.claim_is_current, item.intent_id, item.token):
                            final_detail = "claim_lost"
                        else:
                            self.error = "worker_settle_failed"
                            self.finish("failed")
                            return
                    else:
                        interrupted = await asyncio.to_thread(repo.latest_settlement, item.intent_id)
                elif work.cancel_reason == "claim_lost":
                    final_detail = "claim_lost"
                elif work.cancel_reason != "claim_lost":
                    # 停止/超时/授权撤销：释放 running + token，避免数据库残留。
                    try:
                        settled = await asyncio.to_thread(
                            repo.settle, item.intent_id, item.token, "stopped", "worker_cancelled")
                    except Exception:
                        settled = False
                    if not settled:
                        if await asyncio.to_thread(repo.claim_is_current, item.intent_id, item.token):
                            self.error = "worker_settle_failed"
                            if work.cancel_reason == "worker_killed":
                                self.finish("failed")
                                return
                        else:
                            final_detail = "claim_lost"
                    else:
                        interrupted = await asyncio.to_thread(repo.latest_settlement, item.intent_id)
                    # 单个 Worker 被人工 kill 只结束该工作，Task 继续运行；整体停止仍向上传播。
                    if work.cancel_reason != "worker_killed":
                        raise
            except Exception as exc:  # worker 失败不能悄悄变成完成
                try:
                    settled = await asyncio.to_thread(
                        repo.settle, item.intent_id, item.token, "blocked", type(exc).__name__)
                except Exception:
                    settled = False
                if not settled:
                    if not await asyncio.to_thread(repo.claim_is_current, item.intent_id, item.token):
                        # claim 已转移给新 Worker：旧结果必须丢弃，不能因此终止整个 Task。
                        final_detail = "claim_lost"
                    else:
                        self.error = "worker_settle_failed"
                        self.finish("failed")
                        return
            finally:
                stop_beat.set()
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
                work.ended = True
                self.active_work.pop(item.intent_id, None)
                self._check_pause()
                if not self.ending.is_set():
                    counts = (getattr(result, "write_counts", {}) if result is not None
                              else interrupted.get("counts", {}) or {})
                    observations = (getattr(result, "observations", 0) if result is not None
                                    else (counts.get("observations", 0) if counts else 0))
                    self.event_queue.put_nowait(EngineEvent(
                        self.run_id, "worker_result", work_id=item.intent_id,
                        detail=(result.reason_code if result is not None
                                else (final_detail or "worker_interrupted")),
                        evidence_id=result.evidence_id if result is not None else None,
                        write_counts=counts, observations=observations,
                        fact_ids=tuple(getattr(result, "fact_ids", ())) if result is not None else ()))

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
                if self.agents.checkpointed_worker:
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
