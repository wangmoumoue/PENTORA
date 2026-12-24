"""ARTEX 风格 Planner：由 EngineRuntime 驱动的单轮/多 turn 判断器。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from pentora.agent.artex.models import PlannerDraft, PlannerRoundResult, TriggerEvent, thaw
from pentora.agent.core.models import CallContext, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope


PLANNER_TEMPLATE = PromptTemplate(
    "artex_planner", "v1",
    """你是任务内的 Planner，只负责本轮判断和提交动作，不负责执行工作。
每轮必须从以下 decision 中选择一个：
- progress：创建 Intent，或用证据证明 Goal；
- wait：没有可立即执行的工作时，登记前置等待；
- review：无法继续、需要人工复核。
必须使用数据库中的 Goal node ID、Intent node ID、Fact node ID，禁止使用目标数组序号。
Goal 完成只能通过 proofs 提交，不能通过 finish 文本声明完成。
每个 action 都只影响本任务；禁止引用其他任务节点。
done=true 表示本次 Planner 回合不再继续请求模型；done=false 表示本轮还有后续动作要提交。
progress 必须至少包含一个 intents 或 proofs；wait 的 prerequisite_ids 必须是本任务 paused/blocked/stopped/exhausted 的 Intent；review 必须填写 reason。""",
)


class PlannerAgent:
    """单轮/多 turn Planner；运行循环由 EngineRuntime 管理。"""

    agent_kind = "artex"
    source = "mock"

    def __init__(self, repository, *, source="mock", provider_factory, template=PLANNER_TEMPLATE,
                 max_model_turns=4, max_rounds=100):
        self.repository = repository
        self.source = source
        self.provider_factory = provider_factory
        self.template = template
        self.max_model_turns = max_model_turns
        self.max_rounds = max_rounds
        self.rounds = 0
        self.error = ""
        self.wake_callback = None

    async def plan_round(self, triggers: tuple[TriggerEvent, ...]) -> PlannerRoundResult:
        if self.rounds >= self.max_rounds:
            self.error = "planning_budget_exhausted"
            return PlannerRoundResult("review", "planning_budget_exhausted")
        self.rounds += 1
        total_intents = total_proofs = 0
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
                    }
                    result = await session.run_turn(TurnInput(
                        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                        CallContext(f"{request_id}.{turn}"), output=PlannerDraft,
                    ))
                    draft = PlannerDraft.model_validate(thaw(result.response.parsed))
                    if draft.decision == "review":
                        await asyncio.to_thread(self.repository.apply_plan, draft)
                        self.error = "planning_review"
                        return PlannerRoundResult("review", "planning_review")
                    if draft.decision == "wait":
                        await asyncio.to_thread(self.repository.apply_plan, draft)
                        return PlannerRoundResult("wait", "planning_wait", 1.0, tuple(draft.wait.prerequisite_ids))
                    added_i, added_p = await asyncio.to_thread(self.repository.apply_plan, draft)
                    total_intents += added_i
                    total_proofs += added_p
                    if (added_i or added_p) and self.wake_callback is not None:
                        self.wake_callback()
                    goals, intents, facts = await asyncio.to_thread(self.repository.snapshot)
                    await asyncio.to_thread(self.repository.record_progress, self.rounds, turn + 1,
                                            goals, intents, facts)
                    if draft.done:
                        break
        if total_intents == 0 and total_proofs == 0:
            self.error = "planning_no_progress"
            return PlannerRoundResult("no_progress", "planning_no_progress")
        return PlannerRoundResult("progress", "planning_progress")

    async def goals_met(self) -> bool:
        return await asyncio.to_thread(self.repository.goals_met)