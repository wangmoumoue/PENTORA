import json

from conftest import create_task
from psycopg.types.json import Jsonb

from pentora.agents.context import load_task_context
from pentora.agents.planner.agent import PlannerAgent
from pentora.agents.providers.base import LLMResponse
from pentora.agents.store import AgentStore


class FakePlannerChat:
    def __init__(self, tool_call):
        self.tool_call = tool_call
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content="", tool_calls=[self.tool_call])
        return LLMResponse(content="规划完成。", tool_calls=[])


def _started(client):
    task = create_task(client)
    assert client.post(
        f"/api/tasks/{task['id']}/control", json={"action": "start"},
    ).status_code == 200
    return task


def _goal(database, task_id):
    context = load_task_context(database, task_id)
    return AgentStore(database).create_goal(context, "验证 PlannerAgent", "")


def test_planner_agent_adds_intent(client):
    task = _started(client)
    database = client.app.state.database
    _goal(database, task["id"])
    provider = FakePlannerChat({
        "id": "call_add",
        "type": "function",
        "function": {
            "name": "add_intent",
            "arguments": json.dumps({
                "summary": "计算 hello 摘要",
                "tool_key": "sha256_text",
                "arguments": {"text": "hello"},
            }),
        },
    })

    plan = PlannerAgent(database, provider).plan(task["id"])

    assert len(plan.created_intent_ids) == 1
    assert plan.completed is False
    assert provider.calls == 2


def test_planner_agent_proves_goal_with_fact(client):
    task = _started(client)
    database = client.app.state.database
    goal = _goal(database, task["id"])
    context = load_task_context(database, task["id"])
    with database.connect() as conn:
        fact = conn.execute(
            """
            INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
            VALUES (%s, 'fact', 'confirmed', 'tool', %s) RETURNING *
            """, (context.exploration_id, Jsonb({"summary": "observed proof"})),
        ).fetchone()
    provider = FakePlannerChat({
        "id": "call_prove",
        "type": "function",
        "function": {
            "name": "prove_goal",
            "arguments": json.dumps({
                "goal_id": goal["id"],
                "evidence_id": fact["id"],
                "reason": "fact proves the goal",
            }),
        },
    })

    plan = PlannerAgent(database, provider).plan(task["id"])

    assert plan.completed is True
    after = load_task_context(database, task["id"])
    assert any(node["id"] == goal["id"] and node["state"] == "met" for node in after.goals)
