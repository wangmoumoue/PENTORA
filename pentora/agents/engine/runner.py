"""Event-driven per-task runner.

The planner and worker pool are separate threads.  Workers publish
``worker.result`` / ``finding.created`` / ``asset.discovered`` events; the
planner loop waits on the task inbox, coalesces a burst (debounce), and plans
again.  This mirrors ARTEX's per-task notify loop without copying its Go code.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict

from ..context import load_task_context
from ..goals.agent import GoalAgent
from ..planner.agent import PlannerAgent
from ..store import AgentStore
from ..worker.worker import Worker
from .inbox import TaskEvent, TaskInbox

logger = logging.getLogger(__name__)


class TaskRunner:
    """Per-task engine runtime: planner loop + claim sweep + worker pool.

    Mirrors ARTEX ``Engine.Run`` starting a planner goroutine, a claim-sweep
    goroutine and N worker goroutines for one task.
    """

    def __init__(
        self,
        database,
        provider,
        run,
        *,
        max_workers,
        max_rounds,
        retries=0,
        heartbeat_seconds=30,
        planner_heartbeat_seconds=300,
        debounce_seconds=0.8,
        claim_ttl_seconds=300,
        claim_sweep_seconds=30,
    ):
        self.database = database
        self.provider = provider
        self.run = run
        self.run_id = run["id"]
        self.task_id = run["task_id"]
        self.max_workers = max_workers
        self.max_rounds = max_rounds
        self.retries = retries
        self.heartbeat_seconds = heartbeat_seconds
        self.planner_heartbeat_seconds = planner_heartbeat_seconds
        self.debounce_seconds = debounce_seconds
        self.claim_ttl_seconds = claim_ttl_seconds
        self.claim_sweep_seconds = claim_sweep_seconds

        self.store = AgentStore(database)
        self.inbox = TaskInbox()
        self.planner_agent = (
            PlannerAgent(database, provider)
            if provider is not None and hasattr(provider, "chat")
            else None
        )

        self._stop = threading.Event()
        self._planner_thread = None
        self._sweep_thread = None
        self._worker_threads = []
        self._rounds = 0
        self._active_workers = 0
        self._active_lock = threading.Lock()
        self._cancel_reason = ""
        self._finished = False
        self._finish_lock = threading.Lock()
        self._last_progress = None
        self._stalled_rounds = 0

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    @property
    def alive(self):
        return self._planner_thread is not None and self._planner_thread.is_alive()

    def start(self):
        # ARTEX: if the task already has open/running intents, let workers run
        # them first and wake the planner from worker.result instead of forcing
        # an immediate planning round.
        context = load_task_context(self.database, self.task_id)
        if context.active_intents:
            self.store.reclaim_expired(context, 0)
        else:
            self.inbox.publish("task.start")
        self._planner_thread = threading.Thread(
            target=self.planner_loop,
            name=f"pentora-planner-{self.task_id}",
            daemon=True,
        )
        self._planner_thread.start()
        self._sweep_thread = threading.Thread(
            target=self.claim_sweep_loop,
            name=f"pentora-claim-sweep-{self.task_id}",
            daemon=True,
        )
        self._sweep_thread.start()
        for index in range(self.max_workers):
            thread = threading.Thread(
                target=self.worker_loop,
                args=(index + 1,),
                name=f"pentora-worker-{self.task_id}-{index + 1}",
                daemon=True,
            )
            self._worker_threads.append(thread)
            thread.start()

    def wake(self):
        self.inbox.publish("task.wake")

    def stop(self, reason="stopped"):
        self._cancel_reason = reason
        self._stop.set()
        self.inbox.close()

    def join(self, timeout=None):
        threads = [self._planner_thread, self._sweep_thread, *self._worker_threads]
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in threads:
            if thread is None:
                continue
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)

    # ------------------------------------------------------------------
    # planner loop
    # ------------------------------------------------------------------
    def planner_loop(self):
        try:
            while not self._stop.is_set():
                context = load_task_context(self.database, self.task_id)
                if context.status == "paused":
                    self._heartbeat()
                    self.inbox.wait(
                        timeout=self.planner_heartbeat_seconds, debounce=0,
                    )
                    continue
                if context.status != "running":
                    self._finish("stopped", f"task is {context.status}")
                    return
                if self._rounds >= self.max_rounds:
                    self._finish("paused", "round safety limit reached")
                    return

                self._heartbeat()
                events = self.inbox.wait(
                    timeout=self.planner_heartbeat_seconds,
                    debounce=self.debounce_seconds,
                )
                if self._stop.is_set():
                    break
                if not events:
                    events = [TaskEvent("heartbeat")]

                context = load_task_context(self.database, self.task_id)
                if context.status == "paused":
                    continue
                if context.status != "running":
                    self._finish("stopped", f"task is {context.status}")
                    return
                if not context.goals:
                    GoalAgent(self.database, self.provider).decompose(self.task_id)
                    context = load_task_context(self.database, self.task_id)

                if self._quiet_skip(events, context):
                    continue

                if self.planner_agent is None:
                    self._finish("failed", "PlannerAgent requires a chat-capable provider")
                    return
                plan = self.planner_agent.plan(self.task_id, events)
                if self._stop.is_set():
                    break
                context = load_task_context(self.database, self.task_id)
                if context.status != "running":
                    continue
                self._rounds += 1
                self._emit_plan(context, plan)
                decision, reason = self._decide(plan, events)
                self._save_checkpoint(plan, events, decision, reason)

                if decision == "done":
                    self._finish("done", reason)
                    return
                if decision == "paused":
                    self._finish("paused", reason)
                    return
        except Exception as exc:
            logger.exception(
                "planner loop crashed",
                extra={"task_id": self.task_id, "run_id": self.run_id},
            )
            self._finish("failed", str(exc)[:1000])
        finally:
            if not self._finished:
                state = "paused" if self._cancel_reason == "service shutdown" else "stopped"
                self._finish(state, self._cancel_reason or "planner stopped")

    def _quiet_skip(self, events, context):
        # A heartbeat is a patrol, not a change.  While work is in flight and
        # the open-goal set is unchanged, it should not burn a planning round.
        return (
            len(events) == 1
            and events[0].kind == "heartbeat"
            and context.plan_quiet_mode
            and bool(context.active_intents)
        )

    def _decide(self, plan, events):
        after = load_task_context(self.database, self.task_id)
        active_intents = len(after.active_intents)
        open_goals = [goal for goal in after.goals if goal["state"] == "open"]
        with self._active_lock:
            active_workers = self._active_workers

        # ARTEX: ending is goal-driven.  When no goal is open, wait for already
        # dispatched intents to drain, then finish.
        if not open_goals:
            if active_intents == 0 and active_workers == 0:
                return "done", "no open goals and no active work"
            return "continue", ""

        if not plan.created_intent_ids and active_intents == 0:
            # The planner produced no executable work while goals remain open.
            # Pause for the operator rather than waiting until the heartbeat.
            return "paused", "no executable work; open goals remain"

        done_intents = sum(1 for node in after.intents if node["state"] == "done")
        progress = (len(after.facts), len(after.assets), done_intents)
        all_idle = active_workers == 0
        if all_idle and self._last_progress is not None and progress == self._last_progress:
            self._stalled_rounds += 1
        elif all_idle:
            self._stalled_rounds = 0
        else:
            self._stalled_rounds = 0
        self._last_progress = progress

        if self._stalled_rounds >= 2:
            return "paused", "no progress for 2 rounds"
        return "continue", ""

    def _save_checkpoint(self, plan, events, decision, reason):
        after = load_task_context(self.database, self.task_id)
        with self._active_lock:
            active_workers = self._active_workers
        checkpoint = {
            "round_no": plan.round_no,
            "created_intent_ids": list(plan.created_intent_ids),
            "considered": plan.considered,
            "plan_completed": plan.completed,
            "plan_reason": plan.reason,
            "events": [event.kind for event in events],
            "open_goals": [goal["id"] for goal in after.goals if goal["state"] == "open"],
            "met_goals": [goal["id"] for goal in after.goals if goal["state"] == "met"],
            "active_intents": len(after.active_intents),
            "active_workers": active_workers,
            "decision": decision,
            "waiting_reason": reason,
            "rounds": self._rounds,
        }
        try:
            self.store.save_checkpoint(
                self.run_id, checkpoint, round_no=plan.round_no,
            )
        except Exception:
            logger.exception(
                "failed to save run checkpoint",
                extra={"task_id": self.task_id, "run_id": self.run_id},
            )

    def _emit_plan(self, context, plan):
        try:
            self.store.emit_event(
                context, "plan.completed", asdict(plan), self.run_id,
            )
        except Exception:
            logger.exception(
                "failed to emit plan event",
                extra={"task_id": self.task_id, "run_id": self.run_id},
            )

    # ------------------------------------------------------------------
    # expired-claim sweep
    # ------------------------------------------------------------------
    def claim_sweep_loop(self):
        """Return expired intent claims to the frontier (ARTEX claimSweepLoop)."""
        while not self._stop.is_set():
            if self._stop.wait(self.claim_sweep_seconds):
                return
            try:
                context = load_task_context(self.database, self.task_id)
                if context.status != "running":
                    continue
                reclaimed = self.store.reclaim_expired(
                    context, self.claim_ttl_seconds,
                )
            except Exception:
                logger.exception(
                    "claim sweep failed",
                    extra={"task_id": self.task_id, "run_id": self.run_id},
                )
                continue
            if reclaimed:
                logger.warning(
                    "returned %d expired intent claim(s) to open",
                    reclaimed,
                    extra={"task_id": self.task_id, "run_id": self.run_id},
                )
                self.inbox.publish("intent.reclaimed", {"count": reclaimed})

    # ------------------------------------------------------------------
    # worker pool
    # ------------------------------------------------------------------
    def worker_loop(self, index):
        worker = Worker(
            self.database,
            claim_ttl_seconds=self.claim_ttl_seconds,
            retries=self.retries,
            provider=self.provider,
        )
        owner = f"worker-{index}"
        while not self._stop.is_set():
            try:
                context = load_task_context(self.database, self.task_id)
                if context.status == "paused":
                    self._sleep(0.5)
                    continue
                if context.status != "running":
                    return
                with self._active_lock:
                    self._active_workers += 1
                try:
                    result = worker.run_agent(
                        self.task_id, owner=owner, retries=self.retries,
                    )
                finally:
                    with self._active_lock:
                        self._active_workers -= 1
            except Exception:
                logger.exception(
                    "worker loop failed",
                    extra={"task_id": self.task_id, "worker": owner},
                )
                self._sleep(1.0)
                continue

            if result.state in ("idle", "paused", "stopped"):
                self._sleep(0.5)
                continue
            self._publish_result(result)

    def _publish_result(self, result):
        try:
            context = load_task_context(self.database, self.task_id)
        except Exception:
            return
        payload = asdict(result)
        try:
            self.store.emit_event(context, "worker.result", payload, self.run_id)
        except Exception:
            logger.exception(
                "failed to emit worker event",
                extra={"task_id": self.task_id, "run_id": self.run_id},
            )
        self.inbox.publish("worker.result", payload)

        if result.finding_ids:
            finding_payload = {
                "intent_id": result.intent_id,
                "finding_ids": list(result.finding_ids),
            }
            try:
                self.store.emit_event(
                    context, "finding.created", finding_payload, self.run_id,
                )
            except Exception:
                logger.exception("failed to emit finding event")
            self.inbox.publish("finding.created", finding_payload)

        if result.asset_ids:
            asset_payload = {
                "intent_id": result.intent_id,
                "asset_ids": list(result.asset_ids),
            }
            try:
                self.store.emit_event(
                    context, "asset.discovered", asset_payload, self.run_id,
                )
            except Exception:
                logger.exception("failed to emit asset event")
            self.inbox.publish("asset.discovered", asset_payload)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _heartbeat(self):
        try:
            self.store.heartbeat_run(self.run_id)
        except Exception:
            logger.exception("failed to heartbeat run", extra={"run_id": self.run_id})

    def _sleep(self, seconds):
        self._stop.wait(seconds)

    def _finish(self, state, reason=""):
        with self._finish_lock:
            if self._finished:
                return
            self._finished = True
        self._stop.set()
        self.inbox.close()
        try:
            self.store.finish_run(self.run_id, state, reason)
        except Exception:
            logger.exception(
                "failed to finish run",
                extra={"task_id": self.task_id, "run_id": self.run_id},
            )
        logger.info(
            "resident run finished",
            extra={
                "task_id": self.task_id,
                "run_id": self.run_id,
                "state": state,
                "rounds": self._rounds,
            },
        )
