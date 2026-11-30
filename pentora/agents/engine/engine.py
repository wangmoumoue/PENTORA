"""Agent Engine: Planner rounds, worker pool, events and run lifecycle."""

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from ..context import load_task_context
from ..contracts import RoundResult
from ..goals.agent import GoalAgent
from ..planner.llm import LLMPlannerStrategy
from ..planner.planner import Planner
from ..store import AgentStore
from ..worker.llm import LLMWorkerStrategy
from ..worker.worker import Worker
from .events import AgentEventBus

logger = logging.getLogger(__name__)


def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class AgentEngine:
    def __init__(self, database, max_workers=2, event_bus=None, claim_ttl_seconds=None, provider=None):
        self.database = database
        self.max_workers = max_workers
        self.event_bus = event_bus or AgentEventBus()
        self.claim_ttl_seconds = claim_ttl_seconds or _env_int("PENTORA_INTENT_TTL_SECONDS", 300, 30)
        self.provider = provider

    def _emit(self, context, kind, payload=None, run_id=None):
        event = self.store.emit_event(context, kind, payload, run_id)
        self.event_bus.publish(kind, payload or {})
        return event

    def run_round(self, task_id, max_workers=None, run_id=None, retries=0):
        self.store = AgentStore(self.database)
        context = load_task_context(self.database, task_id)
        reclaimed = self.store.reclaim_expired(context, self.claim_ttl_seconds)
        if reclaimed:
            self._emit(context, "intent.reclaimed", {"count": reclaimed}, run_id)
        if not context.goals:
            GoalAgent(self.database, self.provider).decompose(task_id)
            context = load_task_context(self.database, task_id)
        planner = Planner(
            self.database,
            strategy=LLMPlannerStrategy(self.provider) if self.provider is not None else None,
        )
        plan = planner.plan(task_id)
        self._emit(context, "plan.completed", asdict(plan), run_id)
        context = load_task_context(self.database, task_id)
        if context.status != "running":
            return RoundResult(task_id=task_id, plan=plan, workers=[])
        count = max(1, min(max_workers or self.max_workers, 8))
        with ThreadPoolExecutor(max_workers=count) as pool:
            futures = [
                pool.submit(
                    Worker(
                        self.database,
                        strategy=LLMWorkerStrategy(self.provider) if self.provider is not None else None,
                        claim_ttl_seconds=self.claim_ttl_seconds,
                        retries=retries,
                    ).run_once,
                    task_id, f"worker-{index + 1}", None, retries,
                )
                for index in range(count)
            ]
            workers = [future.result() for future in futures]
        for worker in workers:
            self._emit(context, "worker.result", asdict(worker), run_id)
        if run_id is not None:
            self.store.update_run(run_id, round_no=plan.round_no)
        return RoundResult(task_id=task_id, plan=plan, workers=workers)

    def run(self, task_id, max_rounds=3, max_workers=2, retries=0):
        self.store = AgentStore(self.database)
        context = load_task_context(self.database, task_id)
        run = self.store.start_run(task_id, max(1, min(max_workers, 8)), max(1, max_rounds))
        rounds = []
        state = "done"
        error = ""
        try:
            for _ in range(max(1, max_rounds)):
                context = load_task_context(self.database, task_id)
                if context.status != "running":
                    state = "paused" if context.status == "paused" else "stopped"
                    break
                result = self.run_round(task_id, max_workers, run_id=run["id"], retries=retries)
                rounds.append(result)
                context = load_task_context(self.database, task_id)
                if context.status != "running":
                    state = "paused" if context.status == "paused" else "stopped"
                    break
                if result.plan.completed and not any(
                    worker.state == "running" for worker in result.workers
                ):
                    state = "done"
                    break
                if not result.plan.created_intent_ids and all(
                    worker.state in ("idle", "stopped", "paused", "released")
                    for worker in result.workers
                ):
                    state = "done" if result.plan.completed else "paused"
                    break
            if state == "done":
                context = load_task_context(self.database, task_id)
                if context.active_intents:
                    state = "paused"
        except Exception as exc:
            state = "failed"
            error = str(exc)
            logger.exception("agent run failed", extra={"task_id": task_id, "run_id": run["id"]})
        finally:
            self.store.update_run(run["id"], state=state, error=error)
        return {"run": self.store.update_run(run["id"], state=state, error=error), "rounds": rounds}
