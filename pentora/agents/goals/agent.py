"""Goals Agent: turn a task goal into structured goals and constraints."""

import json
import logging


from ..context import load_task_context
from ..llm_context import llm_call
from ..llm_utils import extract_json
from ..store import AgentStore
from .prompts import GOALS_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


class GoalAgent:
    def __init__(self, database, provider=None):
        self.database = database
        self.provider = provider
        self.store = AgentStore(database)

    def _llm_plan(self, context):
        user = (
            f"任务名称：{context.name}\n"
            f"任务目标：{context.goal}\n"
            f"任务描述：{context.description}\n"
            f"现有范围规则：{json.dumps(context.scope_rules, ensure_ascii=False, default=str)}\n"
            f"现有约束：{json.dumps(context.constraints, ensure_ascii=False, default=str)}\n"
        )
        with llm_call(context.task_id, "goals"):
            response = self.provider.complete(GOALS_SYSTEM_PROMPT, user)
        data = extract_json(response.content)
        goals = data.get("goals") or []
        constraints = data.get("constraints") or []
        normalized_goals = []
        for item in goals[:8]:
            if not isinstance(item, dict):
                continue
            summary = str(item.get("summary") or "").strip()
            if not summary:
                continue
            normalized_goals.append({"summary": summary[:200], "detail": str(item.get("detail") or "")[:4000]})
        normalized_constraints = []
        for item in constraints[:20]:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            text = str(item.get("text") or "").strip()
            if kind in ("allow", "deny") and text:
                normalized_constraints.append({"kind": kind, "text": text[:4000]})
        if not normalized_goals:
            raise ValueError("Goals LLM returned no goals")
        return normalized_goals, normalized_constraints

    def decompose(self, task_id):
        context = load_task_context(self.database, task_id)
        if context.goals:
            return {
                "task_id": task_id,
                "created_goal_ids": [],
                "created_constraint_ids": [],
                "goals": context.goals,
            }
        goals = []
        constraints = []
        if self.provider is not None:
            try:
                goals, constraints = self._llm_plan(context)
            except Exception:
                logger.exception("goals LLM failed; using deterministic fallback", extra={"task_id": task_id})
        if not goals:
            goals = [{"summary": context.goal or context.description or "完成授权测试任务", "detail": context.description}]
        created_goals = []
        for item in goals:
            node = self.store.create_goal(context, item["summary"], item["detail"])
            created_goals.append(node["id"])
        created_constraints = []
        with self.database.connect() as conn:
            existing = {
                row["text"] for row in conn.execute(
                    "SELECT text FROM task_constraints WHERE exploration_id = %s",
                    (context.exploration_id,),
                ).fetchall()
            }
            for item in constraints:
                if item["text"] in existing:
                    continue
                row = conn.execute(
                    """
                    INSERT INTO task_constraints (exploration_id, kind, text, origin)
                    VALUES (%s, %s, %s, 'goals') RETURNING *
                    """, (context.exploration_id, item["kind"], item["text"]),
                ).fetchone()
                created_constraints.append(row["id"])
            self.store.log(
                conn, context.exploration_id, "goals_decomposed",
                f"Created {len(created_goals)} goal(s) and {len(created_constraints)} constraint(s)",
                metadata={"goal_ids": created_goals, "constraint_ids": created_constraints},
            )
        return {
            "task_id": task_id,
            "created_goal_ids": created_goals,
            "created_constraint_ids": created_constraints,
            "goals": created_goals,
        }
