"""Multi-turn PlannerAgent: model -> planning tools -> observations -> model."""

from __future__ import annotations

import json
import logging

from psycopg.types.json import Jsonb

from ...tools.registry import TOOLS
from ..context import load_task_context
from ..contracts import IntentDraft, PlanResult
from ..llm_context import llm_call
from ..store import AgentStore

logger = logging.getLogger(__name__)

MAX_OBSERVATION_CHARS = 10000

PLANNER_SYSTEM_PROMPT = """你是 PENTORA 的 PlannerAgent，负责在授权范围内决定下一步。

工作方式：
1. 通过工具读取当前探索图，再决定创建 Intent、证明 Goal 或添加提示。
2. 不要自己执行扫描工具；执行由 Worker 完成。
3. 每次 add_intent 创建的是“一个 Worker 可以多轮完成的方向”，不要为同一个目标重复创建。
4. 只有证据确实证明目标时才调用 prove_goal；证据不足时保持 Goal 开放。
5. 没有新的可执行方向时，停止调用工具，用一段简洁文本说明原因。
6. 输出不要包装成 JSON；最终回合直接给自然语言。
"""

PLANNER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "graph_overview",
            "description": "读取当前探索图：goals、facts、intents、assets、scope、constraints 和覆盖计数。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_intent",
            "description": "为当前任务创建一个 Intent；Worker 会在授权范围内用工具多轮完成它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "detail": {"type": "string"},
                    "tool_key": {"type": "string"},
                    "arguments": {"type": "object"},
                    "priority": {"type": "integer"},
                    "anchor_asset_ids": {"type": "array", "items": {"type": "integer"}},
                    "depends_on": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["summary", "tool_key", "arguments"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prove_goal",
            "description": "用当前探索图里的 Fact/Finding 证明一个 Goal 已达成。证据必须属于同一任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal_id": {"type": "integer"},
                    "evidence_id": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["goal_id", "evidence_id", "reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_hint",
            "description": "记录一条给后续规划的提示。",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "detail": {"type": "string"},
                    "asset_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["summary"],
                "additionalProperties": False,
            },
        },
    },
]


class PlannerAgent:
    def __init__(self, database, provider, *, max_turns=6):
        self.database = database
        self.provider = provider
        self.max_turns = max_turns
        self.store = AgentStore(database)

    def plan(self, task_id, events=None):
        context = load_task_context(self.database, task_id)
        round_no = self.store.bump_round(context.exploration_id)
        messages = [
            {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
            {"role": "user", "content": self._user_prompt(context, events or ())},
        ]
        created = []
        considered = 0
        final = ""

        for _ in range(self.max_turns):
            with llm_call(task_id, "planner_agent"):
                response = self.provider.chat(messages, PLANNER_TOOLS)
            calls = self._normalize_calls(response.tool_calls)
            if not calls:
                final = (response.content or "").strip()
                break
            messages.append({
                "role": "assistant",
                "content": response.content or "",
                "tool_calls": [call["raw"] for call in calls],
            })
            for call in calls:
                considered += 1
                observation = self._execute_tool(context, call)
                if observation.get("intent_id"):
                    created.append(observation["intent_id"])
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": self._truncate(observation),
                })

        after = load_task_context(self.database, task_id)
        completed = not any(goal["state"] == "open" for goal in after.goals)
        reason = final or (
            f"创建 {len(created)} 个 Intent" if created else "本轮没有创建新 Intent"
        )
        return PlanResult(
            task_id=task_id,
            round_no=round_no,
            created_intent_ids=created,
            considered=considered,
            completed=completed,
            reason=reason[:500],
        )

    def _user_prompt(self, context, events):
        data = {
            "task": {"id": context.task_id, "goal": context.goal, "status": context.status},
            "goals": [
                {"id": node["id"], "state": node["state"], "summary": self._payload(node)}
                for node in context.goals
            ],
            "facts": [
                {"id": node["id"], "state": node["state"], "summary": self._payload(node)}
                for node in context.facts[-20:]
            ],
            "intents": [
                {"id": node["id"], "state": node["state"], "tool_key": (node.get("payload") or {}).get("tool_key")}
                for node in context.intents[-30:]
            ],
            "assets": [
                {"id": asset["id"], "type": asset["type"], "identifier": asset.get("identifier")}
                for asset in context.assets[:30]
            ],
            "scope": context.scope_rules,
            "constraints": context.constraints,
            "events": [
                {"kind": event.kind, "payload": event.payload}
                for event in events[-20:]
            ],
        }
        text = json.dumps(data, ensure_ascii=False, default=str)
        return "当前探索状态与本轮触发事件：\n" + text

    def _execute_tool(self, context, call):
        name = call["name"]
        args = call["arguments"]
        if name == "graph_overview":
            return self._overview(context)
        if name == "add_intent":
            return self._add_intent(context, args)
        if name == "prove_goal":
            return self._prove_goal(context, args)
        if name == "add_hint":
            return self._add_hint(context, args)
        return {"error": f"unknown tool: {name}"}

    def _overview(self, context):
        return {
            "task": {"id": context.task_id, "goal": context.goal},
            "goals": [
                {"id": node["id"], "state": node["state"], "summary": self._payload(node)}
                for node in context.goals
            ],
            "facts": [
                {"id": node["id"], "summary": self._payload(node)}
                for node in context.facts[-20:]
            ],
            "intents": [
                {"id": node["id"], "state": node["state"], "payload": node.get("payload")}
                for node in context.intents[-30:]
            ],
            "assets": [
                {"id": asset["id"], "type": asset["type"], "identifier": asset.get("identifier")}
                for asset in context.assets[:30]
            ],
            "scope": context.scope_rules,
            "constraints": context.constraints,
            "counts": {
                "goals": len(context.goals),
                "facts": len(context.facts),
                "intents": len(context.intents),
                "assets": len(context.assets),
            },
        }

    def _add_intent(self, context, args):
        tool_key = args.get("tool_key")
        if tool_key not in TOOLS:
            return {"error": "unknown tool_key"}
        arguments = args.get("arguments")
        if not isinstance(arguments, dict):
            return {"error": "arguments must be an object"}
        try:
            TOOLS[tool_key].input_model.model_validate(arguments)
        except Exception as exc:  # noqa: BLE001
            return {"error": f"invalid arguments: {exc}"}

        asset_ids = tuple(
            asset_id for asset_id in args.get("anchor_asset_ids") or ()
            if isinstance(asset_id, int) and asset_id in {asset["id"] for asset in context.assets}
        )
        depends_on = tuple(
            intent_id for intent_id in args.get("depends_on") or ()
            if isinstance(intent_id, int) and any(node["id"] == intent_id for node in context.intents)
        )
        goal_id = context.open_goal["id"] if context.open_goal else None
        draft = IntentDraft(
            summary=str(args.get("summary") or "")[:200],
            detail=str(args.get("detail") or "")[:4000],
            tool_key=tool_key,
            arguments=arguments,
            priority=int(args.get("priority", 0)),
            anchor_asset_ids=asset_ids,
            goal_node_id=goal_id,
            depends_on=depends_on,
        )
        node = self.store.create_intent(context, draft)
        return {"intent_id": node["id"], "summary": draft.summary}

    def _prove_goal(self, context, args):
        goal_id = args.get("goal_id")
        evidence_id = args.get("evidence_id")
        reason = str(args.get("reason") or "")[:1000]
        with self.database.connect() as conn:
            goal = conn.execute(
                """
                SELECT * FROM exploration_nodes
                WHERE exploration_id = %s AND id = %s AND kind = 'goal'
                """, (context.exploration_id, goal_id),
            ).fetchone()
            if goal is None:
                return {"error": "goal not found in this task"}
            if goal["state"] != "open":
                return {"error": f"goal is {goal['state']}"}
            evidence = conn.execute(
                """
                SELECT * FROM exploration_nodes
                WHERE exploration_id = %s AND id = %s AND kind IN ('fact', 'finding')
                """, (context.exploration_id, evidence_id),
            ).fetchone()
            if evidence is None:
                return {"error": "evidence must be a fact or finding in this task"}
            if evidence["kind"] == "finding":
                row = conn.execute(
                    "SELECT status FROM findings WHERE node_id = %s", (evidence_id,),
                ).fetchone()
                if row is not None and row["status"] in ("false_positive", "duplicate", "ignored"):
                    return {"error": f"finding is {row['status']}"}

            conn.execute(
                """
                UPDATE exploration_nodes
                SET state = 'met', completed_at = now(),
                    payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb
                WHERE id = %s
                """, (Jsonb({"proof": {"evidence_id": evidence_id, "reason": reason}}), goal_id),
            )
            self.store.log(
                conn, context.exploration_id, "goal_proved",
                f"Goal {goal_id} proved by node {evidence_id}", node_id=goal_id,
                detail=reason,
            )
        return {"goal_id": goal_id, "state": "met", "evidence_id": evidence_id}

    def _add_hint(self, context, args):
        with self.database.connect() as conn:
            node = conn.execute(
                """
                INSERT INTO exploration_nodes (
                    exploration_id, kind, state, origin, payload
                ) VALUES (%s, 'hint', 'active', 'planner', %s)
                RETURNING *
                """, (
                    context.exploration_id,
                    Jsonb({
                        "summary": str(args.get("summary") or "")[:200],
                        "detail": str(args.get("detail") or "")[:4000],
                    }),
                ),
            ).fetchone()
            for asset_id in args.get("asset_ids") or ():
                if isinstance(asset_id, int):
                    conn.execute(
                        "INSERT INTO exploration_anchors (node_id, asset_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (node["id"], asset_id),
                    )
            summary = str(args.get("summary") or "")[:200]
            self.store.log(
                conn, context.exploration_id, "hint_added",
                summary, node_id=node["id"],
            )
        return {"hint_id": node["id"]}

    @staticmethod
    def _normalize_calls(raw_calls):
        calls = []
        for index, raw in enumerate(raw_calls or ()):
            if not isinstance(raw, dict):
                continue
            function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
            name = function.get("name")
            arguments = function.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            if not isinstance(name, str):
                continue
            calls.append({
                "id": str(raw.get("id") or f"call_{index}"),
                "name": name,
                "arguments": arguments if isinstance(arguments, dict) else {},
                "raw": raw,
            })
        return calls

    @staticmethod
    def _payload(node):
        payload = node.get("payload") or {}
        return payload.get("summary") or payload.get("detail") or ""

    @staticmethod
    def _truncate(observation):
        text = json.dumps(observation, ensure_ascii=False, default=str)
        if len(text) > MAX_OBSERVATION_CHARS:
            return text[:MAX_OBSERVATION_CHARS] + "...[truncated]"
        return text
