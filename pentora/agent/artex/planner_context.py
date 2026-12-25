"""Planner 专属上下文构建：紧凑态势 + 按需历史/详情 + Core 预算装配。"""

from __future__ import annotations

import json

from pentora.agent.core.context_assembly import ContextAssembler, ContextSection


def _clip(value, limit=160):
    """按 UTF-8 字节截断，避免中文摘要按字符数截断后超预算。"""
    text = str(value or "")
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:max(0, limit - 3)].decode("utf-8", "ignore") + "…"


def _compact_fact(f, summary_limit=120):
    out = {"fact_id": f.get("fact_id", f.get("node_id")), "state": f.get("state", ""),
           "summary": _clip(f.get("summary", ""), summary_limit)}
    for key in ("source", "provenance", "confidence", "intent_id",
                "outcome", "revisit_condition", "evidence"):
        value = f.get(key)
        if value not in (None, ""):
            out[key] = _clip(value, 80) if key in ("revisit_condition", "evidence") else value
    return out


def _compact_intent(i, summary_limit=120):
    out = {"intent_id": i.get("intent_id", i.get("node_id")), "state": i.get("state", ""),
           "summary": _clip(i.get("summary", ""), summary_limit)}
    if i.get("priority"):
        out["priority"] = i.get("priority")
    if i.get("blocked_reason"):
        out["blocked_reason"] = _clip(i.get("blocked_reason", ""), 80)
    if i.get("not_before"):
        out["not_before"] = i.get("not_before")
    return out


def _compact_detail(detail, payload_limit=800):
    out = {"node_id": detail.get("node_id"), "kind": detail.get("kind"),
           "state": detail.get("state"),
           "summary": _clip(detail.get("summary", ""), 240)}
    if detail.get("blocked_reason"):
        out["blocked_reason"] = _clip(detail.get("blocked_reason", ""), 120)
    if detail.get("payload"):
        out["payload_preview"] = _clip(
            json.dumps(detail["payload"], ensure_ascii=False, sort_keys=True), payload_limit)
    return out


def _todo_item(t):
    if isinstance(t, dict):
        return {"id": t.get("id", ""), "text": str(t.get("text", "")),
                "done": bool(t.get("done", False)),
                "status": t.get("status", "completed" if t.get("done") else "pending")}
    return {"id": t.id, "text": t.text, "done": t.done, "status": t.status}


class PlannerContextBuilder:
    """从 Repository 收集 Planner 需要的分区，并声明压缩变体。"""

    def __init__(self, repository):
        self.repository = repository

    def build(self, *, turn, triggers, todos, previous_progress, feedback,
              history_query="", history_offset=0, detail_node_ids=None, max_bytes=56000):
        goals, intents, facts = self.repository.snapshot()
        relations = self.repository.relations()
        task_context = self.repository.task_context()
        history = self.repository.planning_history()
        selected_details = list(detail_node_ids or [])[:10]
        try:
            details = self.repository.node_details(selected_details) if selected_details else []
        except Exception:
            details = []
        page_raw = self.repository.planning_history_page(history_offset, 20, history_query)

        compact_history = {
            "fact_total": history.get("fact_total", 0),
            "intent_total": history.get("intent_total", 0),
            "oldest_facts": [_compact_fact(f, 90) for f in history.get("oldest_facts", [])],
            "oldest_intents": [_compact_intent(i, 90) for i in history.get("oldest_intents", [])],
        }
        page_full = {
            **{k: page_raw.get(k) for k in ("offset", "limit", "query", "fact_total")},
            "facts": [_compact_fact(f, 100) for f in page_raw.get("facts", [])],
            "intents": [_compact_intent(i, 100) for i in page_raw.get("intents", [])],
        }
        page_compact = {
            "offset": page_raw.get("offset"), "limit": page_raw.get("limit"),
            "query": page_raw.get("query"), "fact_total": page_raw.get("fact_total"),
            "facts": [_compact_fact(f, 60) for f in page_raw.get("facts", [])[:10]],
            "intents": [_compact_intent(i, 60) for i in page_raw.get("intents", [])[:10]],
        }
        page_min = {k: page_raw.get(k) for k in ("offset", "limit", "query", "fact_total")}

        def goal_items(limit):
            return [{"goal_id": g.node_id, "text": _clip(g.text, limit), "state": g.state}
                    for g in goals]

        trigger_full = [dict(kind=t.kind, intent_id=t.intent_id, goal_id=t.goal_id,
                             detail=_clip(t.detail, 120), evidence_id=t.evidence_id,
                             write_counts=t.write_counts, observations=t.observations,
                             fact_ids=list(t.fact_ids)) for t in triggers]
        trigger_min = [{"kind": t.kind, "intent_id": t.intent_id,
                        "evidence_id": t.evidence_id, "detail": _clip(t.detail, 60)}
                       for t in triggers]

        sections = [
            ContextSection("turn", 0, ({"turn": turn},), essential=True),
            ContextSection("task", 0, ({
                "goal": _clip(task_context.get("goal", ""), 500),
                "description": _clip(task_context.get("description", ""), 600),
                "constraints": [{"kind": c.get("kind", ""),
                                 "text": _clip(c.get("text", ""), 200)}
                                for c in task_context.get("constraints", [])],
            },), essential=True),
            ContextSection("goals", 0, (goal_items(240), goal_items(100),), essential=True),
            ContextSection("planner_progress", 0, (previous_progress,), essential=True),
            ContextSection("feedback", 0, ({"feedback": _clip(feedback, 300)},), essential=True),
            ContextSection("triggers", 0, (trigger_full, trigger_min), essential=True),
            ContextSection("intents", 10, (
                [_compact_intent(dict(intent_id=i.node_id, summary=i.summary, state=i.state,
                                      priority=i.priority, blocked_reason=i.blocked_reason,
                                      not_before=i.not_before))
                 for i in intents[-100:]],
                [_compact_intent(dict(intent_id=i.node_id, summary=i.summary, state=i.state,
                                      priority=i.priority, blocked_reason=i.blocked_reason,
                                      not_before=i.not_before), 60)
                 for i in intents[-30:]],
                [{"intent_id": i.node_id, "state": i.state} for i in intents[-10:]],
            )),
            ContextSection("facts", 10, (
                [_compact_fact(dict(fact_id=f.node_id, summary=f.summary, source=f.source,
                                    state=f.state, provenance=f.provenance,
                                    confidence=f.confidence, intent_id=f.intent_id,
                                    outcome=f.outcome, revisit_condition=f.revisit_condition,
                                    evidence=f.evidence)) for f in facts[:50]],
                [_compact_fact(dict(fact_id=f.node_id, summary=f.summary, source=f.source,
                                    state=f.state, provenance=f.provenance,
                                    confidence=f.confidence, intent_id=f.intent_id,
                                    outcome=f.outcome, revisit_condition=f.revisit_condition,
                                    evidence=f.evidence), 60) for f in facts[:20]],
                [{"fact_id": f.node_id, "state": f.state, "provenance": f.provenance}
                 for f in facts[:8]],
            )),
            ContextSection("history", 10, (compact_history, {
                "fact_total": history.get("fact_total", 0),
                "intent_total": history.get("intent_total", 0),
            })),
            # Todo 是跨轮规划记忆：必须是必需且无损，不能被压缩裁剪或丢弃。
            ContextSection("todos", 0, ([_todo_item(t) for t in todos],), essential=True),
            ContextSection("history_page", 20, (page_full, page_compact, page_min)),
            ContextSection("node_details", 20, (
                [_compact_detail(d, 800) for d in details],
                [_compact_detail(d, 300) for d in details],
                [{"node_id": d.get("node_id"), "kind": d.get("kind"),
                  "state": d.get("state")} for d in details],
            )),
            ContextSection("relations", 30, (
                relations[:150],
                relations[:40],
                [],
            )),
        ]
        assembly = ContextAssembler(max_bytes).build(sections)
        return assembly
