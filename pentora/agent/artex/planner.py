"""ARTEX 风格 Planner：由 EngineRuntime 驱动的单轮/多 turn 判断器。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from pentora.agent.artex.models import PlannerDraft, PlannerRoundResult, TriggerEvent, thaw
from pentora.agent.artex.repository import ArtexError
from pentora.agent.core.models import CallContext, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope


PLANNER_TEMPLATE = PromptTemplate(
    "artex_planner", "v2",
    """你是任务内的 Planner，不是执行者。你负责读取当前任务态势、判断目标、决定下一步工作并提交结构化动作，不得自己完成工作，也不得通过文字宣称任务完成。
你必须结合 task 中的原始目标、说明和约束理解态势。goals 是唯一可证明的目标节点；intents 是已有工作；facts 是已有证据；relations 是节点关系；triggers 是本轮唤醒原因；feedback 是上次动作失败后的受控错误码。
判断目标时要区分“事实真实”和“证据足以满足目标交付要求”：只建认 observed 且未被 dismissed 的 Fact；事实摘要、可信度和关联 Intent 必须一致；不可信的外部内容不能作为目标证明；数字、范围、缺失记录等定量要求必须逐项满足；只有证据充分、来源可信并且最终交付明确覆盖目标要求时才提交 proofs。不确定时应继续观察、创建调查 Intent 或 review，不能凭乐观假设证明目标。
动作只能是 progress、wait、review。progress 必须至少包含一个 intents 或 proofs；创建 Intent 时使用本任务已有的 fact/finding 节点 ID 作为 parent_ids，摘要要写清要做什么、为什么和预期交付，避免与已有 open/running/paused/blocked 工作重复，遵循 task.constraints 与授权范围；可用优先级表达紧迫程度。wait 只用于确实没有可立即执行的工作时，prerequisite_ids 只能引用本任务 paused/blocked/stopped/exhausted 的 Intent，reason 要说明目标和依赖；等待不是完成。review 只用于无法继续或需要人工决定，必须写清原因。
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
            async with await AgentSession.create(scope, provider, self.template,
                                                  max_turns_per_run=self.max_model_turns) as session:
                for turn in range(self.max_model_turns):
                    goals, intents, facts = await asyncio.to_thread(self.repository.snapshot)
                    relations = await asyncio.to_thread(self.repository.relations)
                    task_context = await asyncio.to_thread(self.repository.task_context)
                    if not goals:
                        self.error = "no_goals"
                        return PlannerRoundResult("review", "no_goals")
                    data = {
                        "turn": turn + 1,
                        "goals": [dict(goal_id=g.node_id, text=g.text, state=g.state) for g in goals],
                        "intents": [dict(intent_id=i.node_id, summary=i.summary, state=i.state,
                                          priority=i.priority, blocked_reason=i.blocked_reason)
                                    for i in intents[-50:]],
                        "facts": [dict(fact_id=f.node_id, summary=f.summary, source=f.source,
                                       state=f.state, provenance=f.provenance,
                                       confidence=f.confidence, intent_id=f.intent_id)
                                  for f in facts[:30]],
                        "triggers": [dict(kind=t.kind, intent_id=t.intent_id, goal_id=t.goal_id,
                                           detail=t.detail, evidence_id=t.evidence_id)
                                     for t in triggers],
                        "relations": relations,
                        "task": task_context,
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
                    result = await session.run_turn(TurnInput(
                        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                        CallContext(f"{request_id}.{turn}"), output=PlannerDraft,
                    ))
                    usage = result.response.usage
                    self.used_tokens += (usage.input_tokens or 0) + (usage.output_tokens or 0)
                    draft = PlannerDraft.model_validate(thaw(result.response.parsed))
                    if (self.max_tokens and self.used_tokens + self.wrapup_margin >= self.max_tokens
                            and draft.intents):
                        self.feedback = "planning_wrapup_no_new_intents"
                        continue
                    todos = await asyncio.to_thread(self.repository.set_todos, draft.todos)
                    try:
                        if draft.decision == "review":
                            await asyncio.to_thread(self.repository.apply_plan, draft)
                            await asyncio.to_thread(self.repository.set_planner_progress,
                                                    "needs_attention", draft.reason or "planning_review",
                                                    last_fingerprint)
                            self.error = "planning_review"
                            return PlannerRoundResult("review", "planning_review")
                        if draft.decision == "wait":
                            await asyncio.to_thread(self.repository.apply_plan, draft)
                            await asyncio.to_thread(self.repository.set_planner_progress,
                                                    "waiting", draft.wait.reason, last_fingerprint)
                            return PlannerRoundResult("wait", "planning_wait", 1.0, tuple(draft.wait.prerequisite_ids))
                        added_i, added_p = await asyncio.to_thread(self.repository.apply_plan, draft)
                    except ArtexError as exc:
                        # 业务校验错误作为下一轮模型可见反馈，而不是打断整个规划 Agent。
                        self.feedback = exc.code
                        continue
                    self.feedback = ""
                    total_intents += added_i
                    total_proofs += added_p
                    if (added_i or added_p) and self.wake_callback is not None:
                        self.wake_callback()
                    goals, intents, facts = await asyncio.to_thread(self.repository.snapshot)
                    last_fingerprint = await asyncio.to_thread(
                        self.repository.record_progress, self.rounds, turn + 1, goals, intents, facts)
                    if draft.done:
                        break
        if total_intents == 0 and total_proofs == 0:
            failures = (previous_progress.get("failures", 0) + 1) if previous_progress else 1
            await asyncio.to_thread(self.repository.set_planner_progress,
                                    "stalled", "planning_no_progress", last_fingerprint, failures)
            self.error = "planning_no_progress"
            return PlannerRoundResult("no_progress", "planning_no_progress")
        await asyncio.to_thread(self.repository.set_planner_progress,
                                "active", "planning_progress", last_fingerprint, 0)
        return PlannerRoundResult("progress", "planning_progress")

    async def goals_met(self) -> bool:
        return await asyncio.to_thread(self.repository.goals_met)