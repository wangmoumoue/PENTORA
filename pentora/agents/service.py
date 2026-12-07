"""Application service around Goals, PlannerAgent, WorkerAgent and Engine."""

from concurrent.futures import ThreadPoolExecutor

from .context import load_task_context
from .contracts import RoundResult
from .goals.agent import GoalAgent
from .main_agent import MainAgent
from .planner.agent import PlannerAgent
from .store import AgentStore
from .worker.worker import Worker


class AgentStateError(Exception):
    pass


class AgentService:
    def __init__(self, database, provider=None):
        self.database = database
        self.provider = provider

    def _context(self, task_id):
        return load_task_context(self.database, task_id)

    @staticmethod
    def _ensure_running(context):
        if context.status != "running":
            raise AgentStateError(f"task is {context.status}; start it before running agents")

    def _require_chat(self):
        if self.provider is None or not hasattr(self.provider, "chat"):
            raise AgentStateError("PlannerAgent/WorkerAgent require a chat-capable provider")

    def status(self, task_id):
        context = self._context(task_id)
        counts = AgentStore(self.database).counts(context)
        return {
            "task_id": task_id,
            "task_status": context.status,
            "exploration_id": context.exploration_id,
            "round_no": context.round_no,
            "origin_fact_id": context.origin_fact_id,
            "open_goal_id": context.open_goal["id"] if context.open_goal else None,
            "llm_enabled": self.provider is not None,
            **counts,
        }

    def goals(self, task_id):
        return GoalAgent(self.database, self.provider).decompose(task_id)

    def plan(self, task_id):
        context = self._context(task_id)
        self._ensure_running(context)
        self._require_chat()
        if not context.goals:
            GoalAgent(self.database, self.provider).decompose(task_id)
        return PlannerAgent(self.database, self.provider).plan(task_id, events=[])

    def worker(self, task_id, owner="worker-1", intent_id=None):
        context = self._context(task_id)
        self._ensure_running(context)
        self._require_chat()
        return Worker(self.database, provider=self.provider).run_agent(
            task_id, owner=owner, intent_id=intent_id,
        )

    def round(self, task_id, max_workers=2, retries=0):
        context = self._context(task_id)
        self._ensure_running(context)
        self._require_chat()
        if not context.goals:
            GoalAgent(self.database, self.provider).decompose(task_id)
        plan = PlannerAgent(self.database, self.provider).plan(task_id, events=[])
        workers = []
        count = max(1, min(int(max_workers or 2), 8))
        with ThreadPoolExecutor(max_workers=count) as pool:
            futures = [
                pool.submit(
                    Worker(self.database, provider=self.provider).run_agent,
                    task_id, f"worker-{index + 1}", None, retries,
                )
                for index in range(count)
            ]
            workers = [future.result() for future in futures]
        return RoundResult(task_id=task_id, plan=plan, workers=workers)

    def message(self, task_id, text):
        return MainAgent(self.database, self.provider).message(task_id, text)

    def events(self, task_id, after_id=0, limit=50):
        self._context(task_id)
        with self.database.connect() as conn:
            return conn.execute(
                """
                SELECT * FROM agent_events WHERE task_id = %s AND id > %s
                ORDER BY id LIMIT %s
                """, (task_id, after_id, limit),
            ).fetchall()

    def runs(self, task_id, after_id=0, limit=50):
        self._context(task_id)
        with self.database.connect() as conn:
            return conn.execute(
                """
                SELECT * FROM agent_runs WHERE task_id = %s AND id > %s
                ORDER BY id LIMIT %s
                """, (task_id, after_id, limit),
            ).fetchall()
