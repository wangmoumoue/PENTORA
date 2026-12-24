"""ARTEX 风格 Goals：单次任务目标分解并持久化为 Goal 节点。"""

from __future__ import annotations

import asyncio
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from pentora.agent.artex.models import thaw
from pentora.agent.core.models import CallContext, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope


class _Draft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class GoalItemDraft(_Draft):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    vulnclass: Annotated[str, StringConstraints(max_length=100)]


class GoalsDraft(_Draft):
    goals: Annotated[list[GoalItemDraft], Field(max_length=8)]
    reason: Annotated[str, StringConstraints(max_length=500)]


GOALS_TEMPLATE = PromptTemplate(
    "artex_goals", "v1",
    """你是目标分解器，只做一次任务目标分解并写回 Goal 节点。根据 task.goal、task.description 和 task.constraints，把用户目标拆成少量独立、可验证、可直接作为业务最终交付的目标，不得把步骤、工具命令或猜测当成目标，不得扩大用户范围或添加未授权目标。每个目标只需 text 和可选 vulnclass；不创建 Intent、不执行工作、不标记完成。如果无法拆出有效目标，返回空 goals 并说明 reason。不要输出 JSON 以外的文本。""",
    max_render_bytes=8000,
)


class GoalsAgent:
    """一次性 Goals/GoalDecomposer；不拥有循环。"""

    agent_kind = "artex-goals"
    source = "mock"

    def __init__(self, repository, *, provider_factory, source="mock", template=GOALS_TEMPLATE):
        self.repository = repository
        self.provider_factory = provider_factory
        self.source = source
        self.template = template
        self.error = ""

    async def decompose(self) -> tuple[int, ...]:
        goals, intents, facts = await asyncio.to_thread(self.repository.snapshot)
        if goals:
            return tuple(g.node_id for g in goals)
        task = await asyncio.to_thread(self.repository.task_context)
        request_id = "goals-" + __import__("uuid").uuid4().hex
        scope = SessionScope(
            namespace="artex", owner_id="goals",
            conversation_id=f"task-{self.repository.task_id}-run-{self.repository.run_id}-goals",
            task_id=self.repository.task_id, exploration_id=self.repository.exploration_id,
            role="goals", run_id=self.repository.run_id, source=self.source,
            template_id=self.template.template_id, template_version=self.template.version,
        )
        async with self.provider_factory(None, request_id) as provider:
            async with await AgentSession.create(scope, provider, self.template,
                                                  max_turns_per_run=1) as session:
                result = await session.run_turn(TurnInput(
                    __import__("json").dumps(task, ensure_ascii=False, separators=(",", ":")),
                    CallContext(request_id), output=GoalsDraft,
                ))
                draft = GoalsDraft.model_validate(thaw(result.response.parsed))
        if not draft.goals:
            self.error = "goals_empty"
            return ()
        ids = await asyncio.to_thread(
            self.repository.set_goals,
            [(g.text, g.vulnclass) for g in draft.goals],
        )
        return ids
