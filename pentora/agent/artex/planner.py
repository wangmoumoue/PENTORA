"""ARTEX 风格 Planner：由 EngineRuntime 驱动的单轮/多 turn 判断器。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from pentora.agent.artex.models import PlannerDraft, PlannerRoundResult, TriggerEvent, thaw
from pentora.agent.artex.repository import ArtexError
from pentora.agent.core.context import ContextPolicy
from pentora.agent.core.models import CallContext, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope
from pentora.llm.models import LLMError


def _clip(value, limit=160):
    """按 UTF-8 字节截断，避免中文摘要按字符数截断后仍超上下文预算。"""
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


def _compact_intent(i):
    out = {"intent_id": i.get("intent_id", i.get("node_id")), "state": i.get("state", ""),
           "summary": _clip(i.get("summary", ""), 120)}
    if i.get("priority"):
        out["priority"] = i.get("priority")
    if i.get("blocked_reason"):
        out["blocked_reason"] = _clip(i.get("blocked_reason", ""), 80)
    if i.get("not_before"):
        out["not_before"] = i.get("not_before")
    return out


PLANNER_TEMPLATE = PromptTemplate(
    "artex_planner", "v2",
    """你是任务内的 Planner，不是执行者。你负责读取当前任务态势、判断目标、决定下一步工作并提交结构化动作，不得自己完成工作，也不得通过文字宣称任务完成。
你必须结合 task 中的原始目标、说明和约束理解态势。goals 是唯一可证明的目标节点；intents 是已有工作；facts 是已有证据；relations 是节点关系；triggers 是本轮唤醒原因；feedback 是上次动作失败后的受控错误码。todos 是跨轮计划记忆，必须完整返回更新后的列表，每条 todo 使用 status pending/in_progress/completed 表达状态，不能只靠 done；todo 只用于规划，不能替代 Goal/Intent/Proof。planner_progress 是上次持久化状态、fingerprint 和失败次数；相同 fingerprint 且 stalled 时不要重复提交同一动作。history 是紧凑指针：fact_total/intent_total 为总数，oldest_facts/oldest_intents 只展示最早 5 条线索；长任务不要依赖预加载全量历史。history_page 是按 history_query 关键词和 history_offset 偏移分页的结果（默认每页 20 条）；可在输出中设置 history_query/history_offset，下一轮会返回对应页。摘要可能被截断，需要细节时通过分页/关键词检索。
判断目标时要区分“事实真实”和“证据足以满足目标交付要求”：只建认 observed 且未被 dismissed 的 Fact；事实摘要、可信度和关联 Intent 必须一致；不可信的外部内容不能作为目标证明；数字、范围、缺失记录等定量要求必须逐项满足；只有证据充分、来源可信并且最终交付明确覆盖目标要求时才提交 proofs。不确定时应继续观察、创建调查 Intent 或 review，不能凭乐观假设证明目标。
动作只能是 progress、wait、review。progress 必须至少包含一个 intents 或 proofs；创建 Intent 时使用本任务已有的 fact/finding 节点 ID 作为 parent_ids，摘要要写清要做什么、为什么和预期交付，避免与已有 open/running/paused/blocked 工作重复，遵循 task.constraints 与授权范围；可用优先级表达紧迫程度。wait 只用于确实没有可立即执行的工作时，prerequisite_ids 必须是 1..32 个不重复的本任务节点，且只能引用：paused 的 Intent；有非空 blocked_reason 的 blocked Intent；not_before 为未来带时区 RFC3339 时间的 open Intent，且带匹配的整数 not_before_unix；confirmed、outcome=blocked 且 revisit_condition 与 evidence 均非空的 Fact。不得引用 exhausted/stopped/done/不存在/无阻塞原因 blocked 的节点。reason 要说明目标和依赖；等待不是完成。review 只用于无法继续或需要人工决定，必须写清原因。
如果 feedback 非空，先修正该错误再决定，不要重复提交同一失败动作。done 表示整个 Planner 回合是否结束；done=false 时可以继续下一轮并重新读取数据库。禁止输出 JSON 以外的文本。所有决策必须使用数据库 node ID，不能使用目标数组序号。""",
    max_render_bytes=12000,
)


class PlannerAgent:
    """单轮/多 turn Planner；运行循环由 EngineRuntime 管理。"""

    agent_kind = "artex"
    source = "mock"

    def __init__(self, repository, *, source="mock", provider_factory, template=PLANNER_TEMPLATE,
                 max_model_turns=4, max_rounds=100, max_tokens=0, wrapup_margin=0):
        self.repository = repository
        self.source = source
        self.provider_factory = provider_factory
        self.template = template
        self.max_model_turns = max_model_turns
        self.max_rounds = max_rounds
        self.max_tokens = max_tokens
        self.wrapup_margin = wrapup_margin
        self.used_tokens = 0
        self.rounds = 0
        self.error = ""
        self.wake_callback = None
        self.feedback = ""

    async def plan_round(self, triggers: tuple[TriggerEvent, ...]) -> PlannerRoundResult:
        if self.rounds >= self.max_rounds:
            await asyncio.to_thread(self.repository.record_budget_settlement, "planner",
                                    "planning_budget_exhausted",
                                    {"tokens": self.used_tokens, "rounds": self.rounds}, {})
            self.error = "planning_budget_exhausted"
            return PlannerRoundResult("review", "planning_budget_exhausted")
        self.rounds += 1
        previous_progress = await asyncio.to_thread(self.repository.get_planner_progress)
        todos = await asyncio.to_thread(self.repository.get_todos)
        history_query = ""
        history_offset = 0
        before_goals, before_intents, _ = await asyncio.to_thread(self.repository.snapshot)
        before_done = sum(1 for i in before_intents if i.state == "done")
        before_met = sum(1 for g in before_goals if g.state == "met")
        total_intents = total_proofs = 0
        last_fingerprint = previous_progress.get("fingerprint", "") if previous_progress else ""
        request_id = f"planner-{uuid4().hex}"
        scope = SessionScope(
            namespace="artex", owner_id="planner",
            conversation_id=f"task-{self.repository.task_id}-run-{self.repository.run_id}-planner",
            task_id=self.repository.task_id, exploration_id=self.repository.exploration_id,
            role="planner", run_id=self.repository.run_id, source=self.source,
            template_id=self.template.template_id, template_version=self.template.version,
        )
        async with self.provider_factory(None, request_id) as provider:
            async with await AgentSession.create(
                    scope, provider, self.template,
                    policy=ContextPolicy(keep_recent_turns=0),
                    max_turns_per_run=self.max_model_turns) as session:
                for turn in range(self.max_model_turns):
                    goals, intents, facts = await asyncio.to_thread(self.repository.snapshot)
                    relations = await asyncio.to_thread(self.repository.relations)
                    task_context = await asyncio.to_thread(self.repository.task_context)
                    history = await asyncio.to_thread(self.repository.planning_history)
                    history = {**history,
                               "oldest_facts": [_compact_fact(f, 100)
                                                for f in history.get("oldest_facts", [])],
                               "oldest_intents": [_compact_intent(i)
                                                  for i in history.get("oldest_intents", [])]}
                    history_page_raw = await asyncio.to_thread(
                        self.repository.planning_history_page, history_offset, 20, history_query)
                    history_page = {**history_page_raw,
                                    "facts": [_compact_fact(f, 100)
                                              for f in history_page_raw.get("facts", [])],
                                    "intents": [_compact_intent(i)
                                                for i in history_page_raw.get("intents", [])]}
                    if not goals:
                        self.error = "no_goals"
                        return PlannerRoundResult("review", "no_goals")
                    data = {
                        "turn": turn + 1,
                        "goals": [dict(goal_id=g.node_id, text=_clip(g.text, 300), state=g.state)
                                  for g in goals],
                        "intents": [_compact_intent(dict(
                            intent_id=i.node_id, summary=i.summary, state=i.state,
                            priority=i.priority, blocked_reason=i.blocked_reason,
                            not_before=i.not_before)) for i in intents[-100:]],
                        "facts": [_compact_fact(dict(
                            fact_id=f.node_id, summary=f.summary, source=f.source,
                            state=f.state, provenance=f.provenance,
                            confidence=f.confidence, intent_id=f.intent_id,
                            outcome=f.outcome, revisit_condition=f.revisit_condition,
                            evidence=f.evidence)) for f in facts[:80]],
                        "triggers": [dict(kind=t.kind, intent_id=t.intent_id, goal_id=t.goal_id,
                                           detail=t.detail, evidence_id=t.evidence_id,
                                           write_counts=t.write_counts, observations=t.observations,
                                           fact_ids=list(t.fact_ids))
                                     for t in triggers],
                        "relations": relations[:150],
                        "task": {"goal": _clip(task_context.get("goal", ""), 500),
                                 "description": _clip(task_context.get("description", ""), 600),
                                 "constraints": [{"kind": c.get("kind", ""),
                                                  "text": _clip(c.get("text", ""), 200)}
                                                 for c in task_context.get("constraints", [])]},
                        "history": history,
                        "history_page": history_page,
                        "feedback": self.feedback,
                        "planner_progress": previous_progress,
                        "todos": todos,
                    }
                    if self.max_tokens and self.used_tokens >= self.max_tokens:
                        await asyncio.to_thread(self.repository.record_budget_settlement, "planner",
                                                "planning_budget_exhausted",
                                                {"tokens": self.used_tokens, "rounds": self.rounds}, {})
                        await asyncio.to_thread(self.repository.set_planner_progress,
                                                "needs_attention", "planning_budget_exhausted",
                                                last_fingerprint)
                        self.error = "planning_budget_exhausted"
                        return PlannerRoundResult("review", "planning_budget_exhausted")
                    try:
                        result = await session.run_turn(TurnInput(
                            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                            CallContext(f"{request_id}.{turn}"), output=PlannerDraft,
                        ))
                    except LLMError as exc:
                        return await self._record_planning_error(exc, previous_progress)
                    usage = result.response.usage
                    self.used_tokens += (usage.input_tokens or 0) + (usage.output_tokens or 0)
                    draft = PlannerDraft.model_validate(thaw(result.response.parsed))
                    history_query = draft.history_query
                    history_offset = draft.history_offset
                    if (self.max_tokens and self.used_tokens + self.wrapup_margin >= self.max_tokens
                            and draft.intents):
                        self.feedback = "planning_wrapup_no_new_intents"
                        continue
                    try:
                        if draft.decision == "review":
                            await asyncio.to_thread(
                                self.repository.apply_plan, draft, draft.todos,
                                (self.rounds, turn + 1, "needs_attention",
                                 draft.reason or "planning_review", 0, None))
                            self.error = "planning_review"
                            return PlannerRoundResult("review", "planning_review")
                        if draft.decision == "wait":
                            from datetime import datetime, timezone
                            await asyncio.to_thread(
                                self.repository.apply_plan, draft, draft.todos,
                                (self.rounds, turn + 1, "waiting", draft.wait.reason, 0, None))
                            next_check = getattr(self.repository, "last_wait_until", None)
                            if next_check is None:
                                next_check = datetime.now(timezone.utc)
                            delay = max(0.1, (next_check - datetime.now(timezone.utc)).total_seconds())
                            return PlannerRoundResult("wait", "planning_wait", delay,
                                                      tuple(draft.wait.prerequisite_ids))
                        added_i, added_p = await asyncio.to_thread(
                            self.repository.apply_plan, draft, draft.todos,
                            (self.rounds, turn + 1, "active", "planning_progress", 0, None))
                    except ArtexError as exc:
                        # 业务校验错误作为下一轮模型可见反馈，而不是打断整个规划 Agent。
                        self.feedback = exc.code
                        continue
                    self.feedback = ""
                    todos = [{"id": t.id, "text": t.text, "done": t.done, "status": t.status}
                             for t in draft.todos]
                    total_intents += added_i
                    total_proofs += added_p
                    if (added_i or added_p) and self.wake_callback is not None:
                        self.wake_callback()
                    last_fingerprint = getattr(self.repository, "last_progress_fingerprint",
                                               last_fingerprint)
                    if draft.done:
                        break
        after_goals, after_intents, _ = await asyncio.to_thread(self.repository.snapshot)
        after_done = sum(1 for i in after_intents if i.state == "done")
        after_met = sum(1 for g in after_goals if g.state == "met")
        state_progress = (after_done > before_done or after_met > before_met
                          or any(i.state == "running" for i in after_intents)
                          or await asyncio.to_thread(self.repository.has_ready_work))
        if total_intents == 0 and total_proofs == 0 and not state_progress:
            from datetime import datetime, timedelta, timezone
            failures = (previous_progress.get("failures", 0) + 1) if previous_progress else 1
            next_check = datetime.now(timezone.utc) + timedelta(seconds=1)
            last_fingerprint = await asyncio.to_thread(self.repository.planning_fingerprint)
            await asyncio.to_thread(self.repository.set_planner_progress,
                                    "stalled", "planning_no_progress", last_fingerprint,
                                    failures, next_check)
            self.error = "planning_no_progress"
            return PlannerRoundResult("no_progress", "planning_no_progress")
        last_fingerprint = await asyncio.to_thread(self.repository.planning_fingerprint)
        await asyncio.to_thread(self.repository.set_planner_progress,
                                "active", "planning_progress", last_fingerprint, 0)
        return PlannerRoundResult("progress", "planning_progress")

    async def _record_planning_error(self, exc, previous_progress):
        """模型临时异常：按 ARTEX 30s/5m/30m 退避重试，超限 needs_attention。"""
        from datetime import datetime, timedelta, timezone
        retryable = getattr(exc, "code", "") in ("timeout", "transport", "rate_limited")
        fp = await asyncio.to_thread(self.repository.planning_fingerprint)
        prev = previous_progress or {}
        same = prev.get("fingerprint") == fp
        failures = (int(prev.get("failures", 0)) + 1) if same else 1
        code = getattr(exc, "code", "planner_model_error") or "planner_model_error"
        if retryable and failures <= 3:
            delay = (30, 300, 1800)[failures - 1]
            next_check = datetime.now(timezone.utc) + timedelta(seconds=delay)
            await asyncio.to_thread(self.repository.set_planner_progress,
                                    "retrying", code, fp, failures, next_check)
            self.error = "planning_retrying"
            return PlannerRoundResult("wait", "planning_retrying", float(delay), ())
        await asyncio.to_thread(self.repository.set_planner_progress,
                                "needs_attention", code, fp, failures, None)
        self.error = "planning_needs_attention"
        return PlannerRoundResult("review", "planning_needs_attention")

    async def goals_met(self) -> bool:
        return await asyncio.to_thread(self.repository.goals_met)