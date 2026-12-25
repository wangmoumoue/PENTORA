"""统一处理任务操作和执行反馈，按顺序执行并提交事务。"""

from contextlib import contextmanager
import logging
import re
from time import monotonic

from pydantic import ValidationError, TypeAdapter

from ..graphs.asset.models import normalize_domain, normalize_ip, normalize_network
from ..graphs.asset.scope import registrable_domain
from ..graphs.common import PositiveID
from .lifecycle import (
    ACTIVE, FINAL, Conflict, ExecutionError, InvalidConfiguration, UnauthorizedScope,
    TaskNotFound, check, now, remaining, transition,
)
from .manager import TaskManager
from .models import StopRequest, TaskCreateRequest, TaskStatus as S
from .repository import TaskRepository
from .runtime import RuntimeConfig

logger = logging.getLogger(__name__)


class TaskService:
    # 保存任务仓库和运行时管理器，供后续操作使用。
    def __init__(self, repository: TaskRepository, manager: TaskManager):
        self.repo = repository
        self.manager = manager

    # 校验授权范围，在同一事务中创建任务、初始化探索并记录创建活动。
    def create(self, data: TaskCreateRequest):
        for rule in data.scope:
            try:
                if rule.kind == "ip":
                    normalize_ip(rule.value)
                elif rule.kind == "cidr":
                    normalize_network(rule.value)
                else:
                    domain = normalize_domain(rule.value)
                    #判断用户声明的根域名是否为真，防止子域名被当作根域名的情况
                    if rule.kind == "root_domain" and registrable_domain(domain) != domain:
                        raise ValueError("use subdomain for an exact host")
            except ValueError as exc:
                raise InvalidConfiguration(str(exc)) from exc
        with self.repo.transaction() as conn:
            task = self.repo.create(conn, data)
            self.repo.audit(conn, task, "create")
            return task

    @contextmanager
    def run_transaction(self, task_id, run_id):
        """仅允许当前运行写回，持锁期间不等待引擎或其他外部操作。"""
        with self.repo.transaction() as conn:
            task = self.repo.get(conn, task_id, lock=True)
            if task.status != S.RUNNING or task.run_id != run_id:
                raise Conflict("inactive run")
            original = self._current(task).config
            current = self._config(conn, task)
            if not set(original.scope) <= set(current.scope) or original.constraints != current.constraints:
                raise UnauthorizedScope("run authorization changed")
            try:
                yield conn, original
            except BaseException:
                raise
            # 提交前再次核验，撤销先完成时整项回滚。
            current = self._config(conn, self.repo.get(conn, task_id))
            if not set(original.scope) <= set(current.scope) or original.constraints != current.constraints:
                raise UnauthorizedScope("run authorization changed")

    def goal_inputs_in(self, conn, task_id, run_id, exploration_id, config):
        """仅在 run_transaction 持有当前任务锁时提取经复核的运行输入。"""
        task = self.repo.get(conn, task_id)
        if (task.run_id != run_id or task.exploration_id != exploration_id or task.status != S.RUNNING
                or task.llm_profile_id != config.llm_profile_id):
            raise Conflict("inactive goal run")
        profile = self.repo.goal_inputs(conn, task)
        current = self._config(conn, task)
        if not set(config.scope) <= set(current.scope) or config.constraints != current.constraints:
            raise UnauthorizedScope("goal authorization changed")
        return task, profile

    # 按任务编号分页查询，可按任务状态筛选。
    def list(self, after_id, limit, status):
        with self.repo.transaction() as conn:
            return self.repo.list(conn, after_id, limit, status)

    # 查询任务详情，包括授权范围和执行约束。
    def detail(self, task_id):
        with self.repo.transaction() as conn:
            task = self.repo.get(conn, task_id)
            return {**task.model_dump(), "scope": self.repo.scope(conn, task_id),
                    "constraints": self.repo.constraints(conn, task.exploration_id)}

    # 汇总任务关联的资产、发现项和工作节点数量。
    def dashboard(self, task_id):
        with self.repo.transaction() as conn:
            return self.repo.dashboard(conn, self.repo.get(conn, task_id))

    # 分页查询任务生命周期记录或完整活动时间线。
    def history(self, task_id, after_id, limit, *, timeline=False):
        with self.repo.transaction() as conn:
            read = self.repo.timeline if timeline else self.repo.history
            rows = read(conn, self.repo.get(conn, task_id), after_id, limit)
            if not timeline:
                return rows
            sensitive = {"material_goal", "material_goals_initialized", "material_plan",
                         "material_published", "material_result",
                         "document_published", "document_result"}
            return [{k: v for k, v in dict(row).items()
                     if not (row["kind"] in sensitive and k in ("metadata", "detail"))}
                    for row in rows]

    # 拒绝原因单独提交，避免被业务事务回滚。
    @contextmanager
    def _command(self, task_id, action):
        with self.manager.command():
            try:
                yield
            except (Conflict, UnauthorizedScope, InvalidConfiguration, ExecutionError) as exc:
                with self.repo.transaction() as conn:
                    self.repo.audit(conn, self.repo.get(conn, task_id), action, error=str(exc))
                raise

    # 更新基本信息与审计。
    def edit(self, task_id, data):
        with self._command(task_id, "edit"), self.repo.transaction() as conn:
            task = self.repo.get(conn, task_id, lock=True)
            if "llm_profile_id" in data.model_fields_set:
                # 运行中/持有活跃 Runtime 的暂停任务不可换模型；中断或未启动任务可重新绑定。
                if task.status in ACTIVE:
                    raise Conflict("stop active run before changing model profile")
                self.repo.validate_profile(conn, data.llm_profile_id)
            result = self.repo.edit(conn, task, data)
            self.repo.audit(conn, result, "edit", task.status)
            return result

    # 校验模型配置和授权范围，组装剩余时间预算与执行约束。
    def _config(self, conn, task):
        self.repo.validate_profile(conn, task.llm_profile_id)
        if not task.goal.strip() or task.timeout_seconds < 0:
            raise InvalidConfiguration("invalid goal or timeout")
        rules = self.repo.approved(conn, task.id)
        if not rules:
            raise UnauthorizedScope("an approved domain, IP or network is required")
        constraints = self.repo.constraints(conn, task.exploration_id)
        return RuntimeConfig(remaining(task, now()), task.llm_profile_id, rules,
                             tuple((c["kind"], c["text"]) for c in constraints))

    def _sync_budget(self, rt, task):
        # 采样时刻随剩余时长一起传递，控制线程与事件循环排队也消耗预算。
        sampled_at = monotonic()
        self.manager.invoke(rt, "sync_budget", remaining(task, rt.current_time()), sampled_at)

    # 同步更新任务和运行批次的状态，并写入审计记录。
    def _save(self, conn, task, action, status, reason="", requested=""):
        previous = task.status
        rt = self.manager.get(task.id)
        if rt and rt.run_id != task.run_id:
            rt = None
        transition(task, status, reason, at=rt.current_time() if rt else None)
        self.repo.save(conn, task, previous)
        if status == S.INTERRUPTED:
            self.repo.interrupt_runs(conn, task.id)
        elif task.run_id and not (previous == S.INTERRUPTED and status == S.STOPPED):
            self.repo.update_run(conn, task)
        error = reason if status in (S.FAILED, S.TIMEOUT) else ""
        summary = rt.control.summary if rt and status in FINAL | {S.INTERRUPTED} else None
        if summary:
            self.repo.audit(conn, task, action, previous, error, requested=requested, summary=summary)
        elif requested and requested != reason:
            self.repo.audit(conn, task, action, previous, error, requested=requested)
        else:
            self.repo.audit(conn, task, action, previous, error)
        return self.repo.get(conn, task.id)

    # 获取当前任务的运行时，核对运行批次是否一致。
    def _current(self, task):
        rt = self.manager.get(task.id)
        if not rt or rt.run_id != task.run_id:
            raise Conflict("no matching live run")
        return rt

    # 内部调用与 HTTP 共用编号、动作及停止原因规则。
    def control(self, task_id, action, reason=""):
        try:
            TypeAdapter(PositiveID).validate_python(task_id)
            if action == "stop":
                reason = StopRequest(reason=reason).reason
                if re.search(r"(?i)password|secret|token|api[_ -]?key|bearer|://|密码|密钥", reason):
                    reason = "[redacted]"
            elif action not in ("start", "pause", "resume") or reason != "":
                raise InvalidConfiguration("invalid control action or reason")
        except ValidationError:
            raise InvalidConfiguration("invalid task id or stop reason") from None
        with self._command(task_id, action):
            result = self._control(task_id, action, reason)
        if action in ("start", "resume") and result.status == S.FAILED:
            raise ExecutionError(result.end_reason)
        return result

    # 准备和提交分开，等待执行器时不占用连接或行锁。
    def _control(self, task_id, action, reason):
        with self.repo.read_connection() as conn:
            task = self.repo.get(conn, task_id)
            if action != "delete":
                check(task, action)
            launch = action in ("start", "resume") and task.status not in ACTIVE
            if launch and self.manager.active_runtime:
                raise Conflict("another task owns the runtime")
            if action in ("start", "resume"):
                config = self._config(conn, task)
            if launch:
                run_id = self.repo.reserve_run(conn)
        rt = self.manager.get(task_id)
        if rt and rt.last_error:
            raise ExecutionError("runtime reconciliation pending")
        if launch:
            if config.budget == 0:
                return self._commit(task, action, S.TIMEOUT, "budget expired", run_id)
            try:
                rt = self.manager.register(task, run_id, config)
                self.manager.observe(rt, self._reconcile)
                self.manager.invoke(rt, "start")
                if self.manager.invoke(rt, "status") != S.RUNNING or not rt.handle.is_alive():
                    raise ExecutionError("start not confirmed")
            except Exception:
                logger.error("start_failed task=%s run=%s", task.id, run_id)
                try:
                    return self._commit(task, action, S.FAILED, "start failed", run_id)
                finally:
                    if rt:
                        self._repair(rt)
            status = S.RUNNING
        elif task.status not in ACTIVE:
            return self._commit(task, action, None if action == "delete" else S.STOPPED, reason)
        else:
            rt = self._current(task)
            if action in ("stop", "interrupt", "delete"):
                return self._finish(task, rt, action, reason)
            if action == "resume" and (config.scope, config.constraints) != (
                    rt.config.scope, rt.config.constraints):
                raise Conflict("runtime configuration changed, stop this run")
            status = S.RUNNING if action == "resume" else S.PAUSED
        try:
            if not launch:
                self.manager.invoke(rt, action)
                if self.manager.invoke(rt, "status") != status:
                    raise ExecutionError(f"{action} not confirmed")
            result = self._commit(task, action, status, reason, run_id if launch else None)
            self._sync_budget(rt, result)
            return result
        except Exception:
            self._repair(rt)
            raise

    # 重新加锁核对旧批次和状态，防止过期反馈覆盖当前任务。
    def _commit(self, before, action, status, reason, run_id=None):
        with self.repo.transaction() as conn:
            task = self.repo.get(conn, before.id, lock=True)
            if (task.run_id, task.status) != (before.run_id, before.status):
                raise Conflict("task changed")
            if status == S.RUNNING:
                rt = self.manager.get(task.id)
                if not rt or rt.run_id != (run_id or task.run_id):
                    raise Conflict("run changed")
                verified = self._config(conn, task)
                if (verified.scope != rt.config.scope or verified.constraints != rt.config.constraints
                        or verified.llm_profile_id != rt.config.llm_profile_id):
                    raise Conflict("runtime configuration changed")
            if run_id is not None:
                task.run_id = run_id
                rt = self.manager.get(task.id)
                self.repo.new_run(conn, task, rt.max_workers if rt and rt.run_id == run_id else 1)
            if action == "resume":
                # 人工恢复规划中断：重置持久化规划恢复状态，允许新的 run 重新规划。
                conn.execute(
                    "UPDATE planner_progress SET state='active', reason='manual_resume', failures=0, "
                    "next_check_at=NULL, updated_at=now() WHERE exploration_id=%s",
                    (task.exploration_id,),
                )
            if status:
                requested = ""
                if action in ("stop", "interrupt", "delete") and status not in (S.STOPPED, S.INTERRUPTED):
                    requested, reason = reason, status.value
                task = self._save(conn, task, "stop" if action == "delete" else action,
                                  status, reason, requested)
            if action == "delete":
                self.repo.audit(conn, task, "delete", task.status)
                self.repo.delete(conn, task)
            return task

    # 保留原操作直到终态提交，删除失败只补结算，删除需重新请求。
    def _finish(self, task, rt, action, reason, *, retry=False):
        rt.intent = ("stop" if action == "delete" else action, reason)
        try:
            outcome = self.manager.stop(rt)
            if outcome == S.STOPPED and action == "interrupt":
                outcome = S.INTERRUPTED
            elif outcome not in FINAL and outcome != S.INTERRUPTED:
                outcome = S.FAILED
            if (outcome == S.INTERRUPTED and not reason and rt.control.summary
                    and rt.control.summary.get("error") in (
                        "planning_review", "planning_needs_attention",
                        "planning_context_too_large", "goal_model_unavailable")):
                reason = rt.control.summary["error"]
            if action == "delete":
                self.manager.invoke(rt, "close")
            if not reason and rt.control.summary:
                error = rt.control.summary["error"]
                if error in ("authorization_revoked", "authorization_unavailable"):
                    reason = error.replace("_", " ")
            result = self._commit(task, action, outcome, reason or outcome.value)
            self.manager.release(rt)
            return result
        except Exception:
            rt.last_error = "settlement_pending"
            if (rt.handle and rt.handle.is_alive() and not rt.operation.is_alive()
                    and not retry and not rt.control.stop_pending):
                rt.intent = None
                rt.last_error = ""
            raise

    # 独立连接复核提交结果，无法确认时由观察线程接管。
    def _repair(self, rt):
        rt.last_error = "confirmation_pending"
        try:
            self._reconcile(rt)
        except Exception:
            logger.error("confirmation_pending task=%s run=%s", rt.task_id, rt.run_id)

    # 以持久化批次为准恢复控制状态，已结束的执行器只结算一次。
    def _reconcile(self, rt):
        if rt.operation and rt.operation.is_alive():
            raise ExecutionError("control pending")
        alive = rt.handle and rt.handle.is_alive()
        try:
            with self.repo.read_connection() as conn:
                task = self.repo.get(conn, rt.task_id, lock=True)
                authorized = (not alive or task.status != S.RUNNING or
                              set(rt.config.scope) <= set(self.repo.approved(conn, task.id)))
        except TaskNotFound:
            self.manager.release(rt)
            return
        except Exception:
            # 无法核实授权时冻结模拟执行，恢复连接后再按持久化预算校准。
            rt.last_error = "verification_unavailable"
            if alive and self.manager.invoke(rt, "status") == S.RUNNING:
                self.manager.invoke(rt, "freeze")
            raise
        if task.run_id != rt.run_id or task.status not in ACTIVE:
            self.manager.release(rt)
            return
        if not authorized:
            # 授权已撤销，直接停止，避免普通暂停超时后重新放行。
            rt.intent = rt.intent or ("stop", "authorization revoked")
        if self.manager.closed and not rt.intent and alive:
            rt.intent = ("interrupt", "interrupted")
        if rt.intent or not alive:
            action, reason = rt.intent or ("result", "")
            self._finish(task, rt, action, reason, retry=True)
            return
        if rt.last_error:
            actual = self.manager.invoke(rt, "status")
            if actual in ACTIVE and actual != task.status:
                if task.status == S.RUNNING:
                    self._sync_budget(rt, task)
                self.manager.invoke(rt, "resume" if task.status == S.RUNNING else "pause")
                if self.manager.invoke(rt, "status") != task.status:
                    raise ExecutionError("compensation failed")
            self._sync_budget(rt, task)
            rt.last_error = ""

    # 重试耗尽后允许人工复核，仍以执行器实际结果为准。
    def reconcile(self):
        with self.manager.command(internal=True):
            rt = self.manager.active_runtime
            if rt:
                self._reconcile(rt)
                if self.manager.active_runtime is rt and not (rt.observer and rt.observer.is_alive()):
                    rt.retries = 0
                    self.manager.observe(rt, self._reconcile)

    # 忽略过期反馈，避免外部传入的结果覆盖实际状态。
    def feedback(self, task_id, run_id, status):
        with self.manager.command(internal=True):
            rt = self.manager.get(task_id)
            if rt and rt.run_id == run_id and rt.handle and not rt.handle.is_alive():
                self._reconcile(rt)

    # 删除活跃任务前先确认执行器已关闭。
    def delete(self, task_id):
        with self._command(task_id, "delete"):
            self._control(task_id, "delete", "deleted")

    # 将重启后失去执行器的任务标记为中断。
    def recover(self):
        with self.manager.command(), self.repo.transaction() as conn:
            if self.manager.active_runtime:
                raise Conflict("cannot recover while running")
            for task in self.repo.unfinished(conn):
                self._save(conn, task, "recover", S.INTERRUPTED, "interrupted")

    # 先停止接收新操作，再在锁外等待观察线程退出。
    def agent_control(self, task_id, action, *, goal_text="", vulnclass="", goal_id=None,
                      intent_id=None, message="", reason=""):
        from pentora.agent.artex.repository import ArtexRepository
        with self.repo.transaction() as conn:
            task = self.repo.get(conn, task_id)
            exp = task.exploration_id
            run_id = task.run_id or 0
        repo = ArtexRepository(self.repo.exploration.db, self.repo.exploration.store,
                               task_id, exp, run_id)
        applied = False
        if action == "add_goal":
            repo.set_goals([(goal_text, vulnclass)])
            applied = True
        elif action == "abandon_goal" and goal_id:
            applied = repo.abandon_goal(goal_id, reason)
        elif action == "steer_work" and intent_id:
            applied = repo.steer_intent(intent_id, message)
        elif action == "kill_work" and intent_id:
            rt = self.manager.get(task_id)
            cancelled = False
            if rt is not None:
                try:
                    cancelled = bool(self.manager.invoke(rt, "cancel_work", intent_id, reason))
                except Exception:
                    cancelled = False
            applied = cancelled or repo.kill_intent(intent_id, reason)
        if applied and self.manager.get(task_id) is not None:
            try:
                self.notify_agent(task_id, action)
            except Conflict:
                pass
        return {"applied": applied}

    def notify_agent(self, task_id, kind="recheck", detail=""):
        rt = self.manager.get(task_id)
        if rt is None:
            raise Conflict("no active runtime")
        return self.manager.invoke(rt, "notify", kind, detail)

    def close(self):
        try:
            with self.manager.command(internal=True):
                self.manager.closed = True
                rt = self.manager.active_runtime
                if rt:
                    self._reconcile(rt)
        finally:
            self.manager.close()
