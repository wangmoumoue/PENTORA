"""Planner: convert task state into structured Intent nodes."""

from ..context import load_task_context
from ..contracts import PlanResult
from ..store import AgentStore
from .rules import RuleBasedPlannerStrategy


class Planner:
    def __init__(self, database, strategy=None):
        self.database = database
        self.store = AgentStore(database)
        self.strategy = strategy or RuleBasedPlannerStrategy()

    def plan(self, task_id):
        context = load_task_context(self.database, task_id)
        if not context.goals:
            self.store.create_goal(context, context.goal or context.description or "完成授权测试任务")
            context = load_task_context(self.database, task_id)
        round_no = self.store.bump_round(context.exploration_id)
        context.round_no = round_no
        drafts = self.strategy.plan(context)
        created = []
        for draft in drafts:
            node = self.store.create_intent(context, draft)
            created.append(node["id"])
        completed = not created and not context.active_intents
        if created:
            reason = f"创建 {len(created)} 个 Intent"
        elif context.active_intents:
            reason = "仍有待执行或执行中的 Intent"
        else:
            reason = "没有可继续规划的未覆盖目标"
        return PlanResult(
            task_id=task_id,
            round_no=round_no,
            created_intent_ids=created,
            considered=len(drafts),
            completed=completed,
            reason=reason,
        )
