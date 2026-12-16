"""Task use cases. Serialize commands and feedback, including transaction commits."""

from contextlib import contextmanager
import logging

from ..graphs.asset.models import normalize_domain, normalize_ip, normalize_network
from ..graphs.asset.scope import registrable_domain
from .lifecycle import (
    ACTIVE, FINAL, Conflict, ExecutionError, InvalidConfiguration, UnauthorizedScope,
    check, now, remaining, transition,
)
from .manager import TaskManager
from .models import TaskCreateRequest, TaskStatus as S
from .repository import TaskRepository
from .runtime import RuntimeConfig

logger = logging.getLogger(__name__)


class TaskService:
    def __init__(self, repository: TaskRepository, manager: TaskManager):
        self.repo = repository
        self.manager = manager

    def create(self, data: TaskCreateRequest):
        for rule in data.scope:
            try:
                if rule.kind == "ip":
                    normalize_ip(rule.value)
                elif rule.kind == "cidr":
                    normalize_network(rule.value)
                else:
                    domain = normalize_domain(rule.value)
                    if rule.kind == "root_domain" and registrable_domain(domain) != domain:
                        raise ValueError("use subdomain for an exact host")
            except ValueError as exc:
                raise InvalidConfiguration(str(exc)) from exc
        with self.repo.transaction() as conn:
            task = self.repo.create(conn, data)
            self.repo.audit(conn, task, "create")
            return task

    def list(self, after_id, limit, status):
        with self.repo.transaction() as conn:
            return self.repo.list(conn, after_id, limit, status)

    def detail(self, task_id):
        with self.repo.transaction() as conn:
            task = self.repo.get(conn, task_id)
            return {**task.model_dump(), "scope": self.repo.scope(conn, task_id),
                    "constraints": self.repo.constraints(conn, task.exploration_id)}

    def dashboard(self, task_id):
        with self.repo.transaction() as conn:
            return self.repo.dashboard(conn, self.repo.get(conn, task_id))

    def history(self, task_id, after_id, limit, *, timeline=False):
        with self.repo.transaction() as conn:
            read = self.repo.timeline if timeline else self.repo.history
            return read(conn, self.repo.get(conn, task_id), after_id, limit)

    @contextmanager
    def _command(self, task_id, action):
        with self.manager.lock:
            if self.manager.closed:
                raise Conflict("service shutting down")
            try:
                with self.repo.transaction() as conn:
                    task = self.repo.get(conn, task_id, lock=True)
                    yield conn, task
                if action in {"stop", "delete", "interrupt"}:
                    rt = self.manager.get(task_id)
                    if rt:
                        self.manager.release(rt)
            except (Conflict, UnauthorizedScope, InvalidConfiguration, ExecutionError) as exc:
                # A rejected operation must survive the rollback of its transaction.
                with self.repo.transaction() as conn:
                    self.repo.audit(conn, self.repo.get(conn, task_id), action, error=str(exc))
                raise

    def edit(self, task_id, data):
        with self._command(task_id, "edit") as (conn, task):
            result = self.repo.edit(conn, task, data)
            self.repo.audit(conn, result, "edit", task.status)
            return result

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

    def _save(self, conn, task, action, status, reason=""):
        previous = task.status
        transition(task, status, reason)
        self.repo.save(conn, task, previous)
        if status == S.INTERRUPTED:
            self.repo.interrupt_runs(conn, task.id)
        elif task.run_id and not (previous == S.INTERRUPTED and status == S.STOPPED):
            self.repo.update_run(conn, task)
        self.repo.audit(conn, task, action, previous, reason if status in (S.FAILED, S.TIMEOUT) else "")
        return self.repo.get(conn, task.id)

    def _current(self, task):
        rt = self.manager.get(task.id)
        if not rt or rt.run_id != task.run_id:
            raise Conflict("no matching live run")
        return rt

    def _launch(self, conn, task, action):
        if self.manager.active_runtime:
            raise Conflict("another task owns the runtime")
        config = self._config(conn, task)
        task.run_id = self.repo.new_run(conn, task)
        if config.budget == 0:
            return self._save(conn, task, action, S.TIMEOUT, "budget expired")
        rt = None
        try:
            rt = self.manager.register(task, task.run_id, config)
            rt.handle = rt.control.start()
            if rt.control.status() != S.RUNNING or not rt.handle.is_alive():
                raise ExecutionError("start not confirmed")
            self.manager.observe(rt, self.feedback)
        except Exception as exc:
            if rt:
                self.manager.release(rt)
            logger.exception("task %s start failed", task.id)
            return self._save(conn, task, action, S.FAILED, f"start failed: {type(exc).__name__}")
        return self._save(conn, task, action, S.RUNNING)

    def _finish(self, conn, task, rt, action, reason):
        outcome = self.manager.stop(rt)
        if outcome == S.STOPPED:
            outcome = S.INTERRUPTED if action == "interrupt" else S.STOPPED
        elif outcome in FINAL:
            reason = outcome.value
        else:
            outcome, reason = S.FAILED, "unexpected executor exit"
        return self._save(conn, task, action, outcome, reason)

    def control(self, task_id, action, reason=""):
        result = self._control(task_id, action, reason)
        # The failed run and audit entry must commit before returning an error.
        if action in {"start", "resume"} and result.status == S.FAILED:
            raise ExecutionError(result.end_reason)
        return result

    def _control(self, task_id, action, reason):
        with self.manager.lock:
            before = self.manager.get(task_id)
            original = before.control.status() if before else None
            try:
                with self._command(task_id, action) as (conn, task):
                    check(task, action)
                    if task.status in (S.CREATED, S.INTERRUPTED):
                        if action == "stop":
                            return self._save(conn, task, action, S.STOPPED, reason)
                        return self._launch(conn, task, action)
                    rt = self._current(task)
                    if action in ("stop", "interrupt"):
                        return self._finish(conn, task, rt, action, reason)
                    if action == "resume":
                        config = self._config(conn, task)
                        if (config.scope, config.constraints) != (rt.config.scope, rt.config.constraints):
                            raise Conflict("runtime configuration changed, stop this run")
                    expected = S.RUNNING if action == "resume" else S.PAUSED
                    try:
                        if action == "resume":
                            rt.control.resume()
                        else:
                            rt.control.pause()
                    except Exception as exc:
                        raise ExecutionError(f"{action} failed") from exc
                    if rt.control.status() != expected:
                        raise ExecutionError(f"{action} not confirmed")
                    return self._save(conn, task, action, expected)
            except Exception:
                # Compensate a failed commit after the executor changed state.
                rt = self.manager.get(task_id)
                if rt and rt is not before:
                    self.manager.release(rt)
                elif rt and original == S.RUNNING and rt.control.status() == S.PAUSED:
                    rt.control.resume()
                elif rt and original == S.PAUSED and rt.control.status() == S.RUNNING:
                    rt.control.pause()
                raise

    def feedback(self, task_id, run_id, status):
        with self.manager.lock:
            rt = self.manager.get(task_id)
            if not rt or rt.run_id != run_id or rt.handle.is_alive():
                return
            with self.repo.transaction() as conn:
                task = self.repo.get(conn, task_id, lock=True)
                if task.run_id == run_id and task.status in ACTIVE:
                    if status not in FINAL:
                        status = S.FAILED
                    self._save(conn, task, "result", status, status.value)
            self.manager.release(rt)

    def delete(self, task_id):
        with self._command(task_id, "delete") as (conn, task):
            if task.status in ACTIVE:
                task = self._finish(conn, task, self._current(task), "stop", "deleted")
            self.repo.audit(conn, task, "delete", task.status)
            self.repo.delete(conn, task)

    def recover(self):
        with self.manager.lock, self.repo.transaction() as conn:
            if self.manager.active_runtime:
                raise Conflict("cannot recover while running")
            for task in self.repo.unfinished(conn):
                self._save(conn, task, "recover", S.INTERRUPTED, "interrupted")

    def close(self):
        with self.manager.lock:
            try:
                rt = self.manager.active_runtime
                if rt:
                    self.control(rt.task_id, "interrupt", "interrupted")
            finally:
                self.manager.close()
