"""LangGraph orchestration for PENTORA's Planner/Worker loop."""

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from langgraph.graph import END, START, StateGraph

from ..context import load_task_context
from ..contracts import RoundResult
from ..goals.agent import GoalAgent
from ..planner.llm import LLMPlannerStrategy
from ..planner.planner import Planner
from ..store import AgentStore
from ..worker.llm import LLMWorkerStrategy
from ..worker.worker import Worker
from .state import AgentGraphState

logger = logging.getLogger(__name__)


class AgentGraph:
    """Builds the compiled graphs used by :class:`AgentEngine`.

    The graph owns only control flow. Planning, worker execution and persistence
    remain in the existing role/store modules so the HTTP API and tests keep the
    same contracts.
    """

    def __init__(self, engine):
        self.engine = engine
        self.round_graph = self._build(round_only=True)
        self.run_graph = self._build(round_only=False)

    # ------------------------------------------------------------------
    # graph definition
    # ------------------------------------------------------------------
    def _build(self, *, round_only: bool):
        builder = StateGraph(AgentGraphState)
        builder.add_node("prepare", self._prepare)
        builder.add_node("goals", self._goals)
        builder.add_node("plan", self._plan)
        builder.add_node("execute", self._execute)
        builder.add_edge(START, "prepare")
        if round_only:
            builder.add_edge("prepare", "goals")
        else:
            builder.add_conditional_edges(
                "prepare", self._after_prepare, {"goals": "goals", "end": END},
            )
        builder.add_edge("goals", "plan")
        builder.add_edge("plan", "execute")
        if round_only:
            builder.add_edge("execute", END)
        else:
            builder.add_node("evaluate", self._evaluate)
            builder.add_edge("execute", "evaluate")
            builder.add_conditional_edges(
                "evaluate", self._after_evaluate, {"plan": "plan", "end": END},
            )
        return builder.compile()

    # ------------------------------------------------------------------
    # nodes
    # ------------------------------------------------------------------
    def _prepare(self, state: AgentGraphState):
        self.engine.store = AgentStore(self.engine.database)
        context = load_task_context(self.engine.database, state["task_id"])
        if context.status != "running":
            return {
                "state": "paused" if context.status == "paused" else "stopped",
                "error": "",
            }
        reclaimed = self.engine.store.reclaim_expired(context, self.engine.claim_ttl_seconds)
        if reclaimed:
            self.engine._emit(
                context, "intent.reclaimed", {"count": reclaimed}, state.get("run_id"),
            )
        return {"state": "running", "error": ""}

    def _goals(self, state: AgentGraphState):
        context = load_task_context(self.engine.database, state["task_id"])
        if not context.goals:
            GoalAgent(self.engine.database, self.engine.provider).decompose(state["task_id"])
            context = load_task_context(self.engine.database, state["task_id"])
        return {"state": "running" if context.status == "running" else state.get("state", "running")}

    def _plan(self, state: AgentGraphState):
        context = load_task_context(self.engine.database, state["task_id"])
        if context.status != "running":
            return {"state": "paused" if context.status == "paused" else "stopped"}
        planner = Planner(
            self.engine.database,
            strategy=(
                LLMPlannerStrategy(self.engine.provider)
                if self.engine.provider is not None else None
            ),
        )
        plan = planner.plan(state["task_id"])
        self.engine._emit(context, "plan.completed", asdict(plan), state.get("run_id"))
        return {"plan": plan, "state": "running"}

    def _execute(self, state: AgentGraphState):
        task_id = state["task_id"]
        plan = state.get("plan")
        context = load_task_context(self.engine.database, task_id)
        workers = []
        if plan is not None and context.status == "running":
            count = max(1, min(state.get("max_workers") or self.engine.max_workers, 8))
            retries = state.get("retries", 0)
            with ThreadPoolExecutor(max_workers=count) as pool:
                futures = [
                    pool.submit(
                        Worker(
                            self.engine.database,
                            strategy=(
                                LLMWorkerStrategy(self.engine.provider)
                                if self.engine.provider is not None else None
                            ),
                            claim_ttl_seconds=self.engine.claim_ttl_seconds,
                            retries=retries,
                        ).run_once,
                        task_id, f"worker-{index + 1}", None, retries,
                    )
                    for index in range(count)
                ]
                workers = [future.result() for future in futures]
            for worker in workers:
                self.engine._emit(context, "worker.result", asdict(worker), state.get("run_id"))
        if plan is not None:
            result = RoundResult(task_id=task_id, plan=plan, workers=workers)
            rounds = [*state.get("rounds", []), result]
            run_id = state.get("run_id")
            if run_id is not None:
                self.engine.store.update_run(run_id, round_no=plan.round_no)
            return {
                "rounds": rounds,
                "round_index": state.get("round_index", 0) + 1,
                "state": "running" if context.status == "running" else (
                    "paused" if context.status == "paused" else "stopped"
                ),
            }
        return {"rounds": state.get("rounds", []), "state": "paused"}

    def _evaluate(self, state: AgentGraphState):
        context = load_task_context(self.engine.database, state["task_id"])
        if context.status != "running":
            return {"state": "paused" if context.status == "paused" else "stopped"}
        rounds = state.get("rounds", [])
        last = rounds[-1] if rounds else None
        if last is None:
            return {"state": "done" if not context.active_intents else "paused"}
        if last.plan.completed and not any(worker.state == "running" for worker in last.workers):
            return {"state": "done"}
        if not last.plan.created_intent_ids and all(
            worker.state in ("idle", "stopped", "paused", "released")
            for worker in last.workers
        ):
            return {"state": "done" if last.plan.completed else "paused"}
        if state.get("round_index", 0) >= state.get("max_rounds", 1):
            return {"state": "paused" if context.active_intents else "done"}
        return {"state": "running"}

    # ------------------------------------------------------------------
    # conditional routers
    # ------------------------------------------------------------------
    @staticmethod
    def _after_prepare(state: AgentGraphState):
        return "goals" if state.get("state") == "running" else "end"

    @staticmethod
    def _after_evaluate(state: AgentGraphState):
        return "plan" if state.get("state") == "running" else "end"
