"""Process-level supervisor for resident agent runs.

The supervisor owns one :class:`TaskRunner` thread per running task.  HTTP
handlers only create/wake/pause/stop runs; they never execute the agent loop
themselves.
"""

from __future__ import annotations

import logging
import os
import threading

from ..context import load_task_context
from ..store import AgentStore
from .runner import TaskRunner

logger = logging.getLogger(__name__)


class TaskNotRunning(Exception):
    """The task is not in the ``running`` state."""


class SupervisorBusy(Exception):
    """The configured running-task limit has been reached."""


class ProviderUnavailable(Exception):
    """The engine requires a chat-capable LLM provider."""


def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _env_float(name, default, minimum=0.1):
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class TaskSupervisor:
    def __init__(
        self,
        database,
        provider=None,
        *,
        max_tasks=None,
        heartbeat_seconds=None,
    ):
        self.database = database
        self.provider = provider
        self.max_tasks = max_tasks or _env_int("PENTORA_MAX_RUNNING_TASKS", 4)
        self.heartbeat_seconds = heartbeat_seconds or _env_int(
            "PENTORA_AGENT_HEARTBEAT_SECONDS", 30,
        )
        self.planner_heartbeat_seconds = _env_int(
            "PENTORA_PLANNER_HEARTBEAT_SECONDS", 300, 5,
        )
        self.debounce_seconds = _env_float("PENTORA_PLANNER_DEBOUNCE_SECONDS", 0.8)
        self.claim_ttl_seconds = _env_int("PENTORA_INTENT_TTL_SECONDS", 300, 30)
        self.claim_sweep_seconds = _env_int("PENTORA_INTENT_SWEEP_SECONDS", 30, 5)
        self._lock = threading.RLock()
        self._runners = {}
        self._closed = False

    # ------------------------------------------------------------------
    # control plane
    # ------------------------------------------------------------------
    def ensure(self, task_id, *, max_workers=2, max_rounds=100, retries=0):
        """Start a run for ``task_id`` or wake the existing one.

        Returns the ``agent_runs`` row.  The caller gets its id immediately;
        the actual loop runs on a supervisor-owned thread.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("supervisor is shut down")
            if self.provider is None or not hasattr(self.provider, "chat"):
                raise ProviderUnavailable(
                    "PlannerAgent/WorkerAgent require a chat-capable LLM provider",
                )
            self._prune()

            runner = self._runners.get(task_id)
            if runner is not None and runner.alive:
                runner.wake()
                return runner.run

            if len(self._runners) >= self.max_tasks:
                raise SupervisorBusy(
                    f"at most {self.max_tasks} tasks can run at once",
                )

            context = load_task_context(self.database, task_id)
            if context.status != "running":
                raise TaskNotRunning(
                    f"task is {context.status}; start it before running agents",
                )

            max_workers = max(1, min(int(max_workers or 2), 8))
            max_rounds = max(1, min(int(max_rounds or 100), 1000))
            store = AgentStore(self.database)
            run = store.start_run(
                task_id, max_workers, max_rounds, lease_owner="supervisor",
            )
            runner = TaskRunner(
                self.database,
                self.provider,
                run,
                max_workers=max_workers,
                max_rounds=max_rounds,
                retries=max(0, min(int(retries or 0), 3)),
                heartbeat_seconds=self.heartbeat_seconds,
                planner_heartbeat_seconds=self.planner_heartbeat_seconds,
                debounce_seconds=self.debounce_seconds,
                claim_ttl_seconds=self.claim_ttl_seconds,
                claim_sweep_seconds=self.claim_sweep_seconds,
            )
            self._runners[task_id] = runner
            runner.start()
            logger.info(
                "agent run started",
                extra={"task_id": task_id, "run_id": run["id"]},
            )
            return run

    def run(self, task_id, **kwargs):
        """ARTEX-style entry point: start or wake a task's resident loops."""
        return self.ensure(task_id, **kwargs)

    def wake(self, task_id):
        with self._lock:
            runner = self._runners.get(task_id)
        if runner is not None:
            runner.wake()

    def pause(self, task_id):
        # The runner observes tasks.status at the next round boundary; waking
        # it shortens the wait when it is already idle.
        self.wake(task_id)

    def stop(self, task_id):
        with self._lock:
            runner = self._runners.get(task_id)
        if runner is not None:
            runner.stop("stopped")

    def status(self, task_id):
        with self.database.connect() as conn:
            return conn.execute(
                "SELECT * FROM agent_runs WHERE task_id = %s ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()

    # ------------------------------------------------------------------
    # startup / shutdown
    # ------------------------------------------------------------------
    def recover(self):
        """Turn crash-left runs into new runs for tasks that are still running."""
        with self.database.connect() as conn:
            stale = conn.execute(
                """
                UPDATE agent_runs SET
                    state = 'interrupted',
                    error = 'process restarted',
                    finished_at = now()
                WHERE state IN ('running', 'queued')
                RETURNING id, task_id, max_workers, max_rounds
                """
            ).fetchall()
        if stale:
            logger.warning("recovering %d interrupted agent run(s)", len(stale))

        seen = set()
        for row in stale:
            task_id = row["task_id"]
            if task_id in seen:
                continue
            seen.add(task_id)
            try:
                context = load_task_context(self.database, task_id)
                if context.status != "running":
                    continue
                self.ensure(
                    task_id,
                    max_workers=row["max_workers"],
                    max_rounds=row["max_rounds"],
                )
            except Exception:
                logger.exception(
                    "failed to recover task",
                    extra={"task_id": task_id, "run_id": row["id"]},
                )

    def shutdown(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            runners = list(self._runners.values())
        for runner in runners:
            runner.stop("service shutdown")
        for runner in runners:
            runner.join(timeout=5)
        logger.info("agent supervisor stopped (%d runner(s))", len(runners))

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _prune(self):
        for task_id, runner in list(self._runners.items()):
            if not runner.alive:
                self._runners.pop(task_id, None)


# The process-level engine is the supervisor; kept as an ARTEX-like name.
Engine = TaskSupervisor
