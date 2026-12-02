"""Agent Engine backed by LangGraph orchestration."""

import logging
import os

from ..store import AgentStore
from ..graph import AgentGraph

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
        self.event_bus = event_bus
        self.claim_ttl_seconds = claim_ttl_seconds or _env_int("PENTORA_INTENT_TTL_SECONDS", 300, 30)
        self.provider = provider
        self.store = None
        self.graph = AgentGraph(self)
        if self.event_bus is None:
            from .events import AgentEventBus
            self.event_bus = AgentEventBus()

    def _emit(self, context, kind, payload=None, run_id=None):
        event = self.store.emit_event(context, kind, payload, run_id)
        self.event_bus.publish(kind, payload or {})
        return event

    def run_round(self, task_id, max_workers=None, run_id=None, retries=0):
        """Run exactly one LangGraph round and return its RoundResult."""
        self.store = AgentStore(self.database)
        state = self.graph.round_graph.invoke({
            "task_id": task_id,
            "max_workers": max(1, min(max_workers or self.max_workers, 8)),
            "retries": retries,
            "run_id": run_id,
            "round_index": 0,
            "rounds": [],
            "state": "running",
        })
        rounds = state.get("rounds", [])
        if not rounds:
            raise RuntimeError("LangGraph round finished without a RoundResult")
        return rounds[0]

    def run(self, task_id, max_rounds=3, max_workers=2, retries=0):
        """Run the full LangGraph goal/plan/execute/evaluate loop."""
        self.store = AgentStore(self.database)
        run = self.store.start_run(
            task_id, max(1, min(max_workers, 8)), max(1, max_rounds),
        )
        state = {
            "task_id": task_id,
            "max_rounds": max(1, max_rounds),
            "max_workers": max(1, min(max_workers, 8)),
            "retries": retries,
            "run_id": run["id"],
            "round_index": 0,
            "rounds": [],
            "state": "done",
            "error": "",
        }
        try:
            state = self.graph.run_graph.invoke(state)
        except Exception as exc:
            state = {**state, "state": "failed", "error": str(exc)}
            logger.exception("agent run failed", extra={"task_id": task_id, "run_id": run["id"]})
        final_state = state.get("state", "done")
        error = state.get("error", "")
        self.store.update_run(run["id"], state=final_state, error=error)
        return {
            "run": self.store.update_run(run["id"], state=final_state, error=error),
            "rounds": state.get("rounds", []),
        }
