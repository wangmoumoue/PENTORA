"""ARTEX 风格 MainAgent：自然语言会话 + 受控目标/工作操作。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from pentora.agent.artex.models import thaw
from pentora.agent.core.models import CallContext, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope


class _Draft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class MainDraft(_Draft):
    action: Literal["add_goal", "abandon_goal", "steer_work", "kill_work", "none"]
    goal_text: Annotated[str, StringConstraints(max_length=500)]
    vulnclass: Annotated[str, StringConstraints(max_length=100)]
    goal_id: Annotated[int, Field(ge=0)]
    intent_id: Annotated[int, Field(ge=0)]
    message: Annotated[str, StringConstraints(max_length=500)]
    reason: Annotated[str, StringConstraints(max_length=500)]


MAIN_TEMPLATE = PromptTemplate(
    "artex_main", "v1",
    """你是任务的人工接口 MainAgent。你只能通过受控动作管理目标和工作，不能执行 Worker 工作，不能伪造 GoalProof，不能改变证据或绕过授权。
读取 task、goals、intents 和用户消息，选择且只选择一个 action：
add_goal：新增用户明确要求的目标，填写 goal_text/vulnclass；
abandon_goal：废弃一个本任务 open Goal，填写 goal_id 和 reason；
steer_work：给本任务 Intent 注入纠偏说明，填写 intent_id 和 message；
kill_work：停止本任务一个 Intent，填写 intent_id 和 reason；
none：不需要操作时填写 reason。
未使用的字段必须填写空字符串或 0。所有 ID 必须来自本任务。不要输出 JSON 以外文本。""",
    max_render_bytes=8000,
)


class MainAgent:
    def __init__(self, repository, *, provider_factory, source="mock", template=MAIN_TEMPLATE,
                 notify=None):
        self.repository = repository
        self.provider_factory = provider_factory
        self.source = source
        self.template = template
        self.notify = notify

    async def chat(self, message: str, segment: int = 1) -> MainDraft:
        goals, intents, facts = await __import__("asyncio").to_thread(self.repository.snapshot)
        task = await __import__("asyncio").to_thread(self.repository.task_context)
        data = {
            "message": message,
            "task": task,
            "goals": [dict(goal_id=g.node_id, text=g.text, state=g.state) for g in goals],
            "intents": [dict(intent_id=i.node_id, summary=i.summary, state=i.state,
                              blocked_reason=i.blocked_reason) for i in intents[-50:]],
        }
        request_id = "main-" + __import__("uuid").uuid4().hex
        scope = SessionScope(
            namespace="artex", owner_id="main",
            conversation_id=f"task-{self.repository.task_id}-main",
            task_id=self.repository.task_id, exploration_id=self.repository.exploration_id,
            role="main", run_id=None, work_id=None, segment=segment, source=self.source,
            template_id=self.template.template_id, template_version=self.template.version,
        )
        async with self.provider_factory(None, request_id) as provider:
            async with await AgentSession.create(scope, provider, self.template,
                                                  max_turns_per_run=1) as session:
                result = await session.run_turn(TurnInput(
                    __import__("json").dumps(data, ensure_ascii=False, separators=(",", ":")),
                    CallContext(request_id), output=MainDraft,
                ))
                draft = MainDraft.model_validate(thaw(result.response.parsed))
        applied = False
        if draft.action == "add_goal" and draft.goal_text.strip():
            await __import__("asyncio").to_thread(
                self.repository.set_goals, [(draft.goal_text, draft.vulnclass)])
            applied = True
        elif draft.action == "abandon_goal" and draft.goal_id:
            applied = await __import__("asyncio").to_thread(
                self.repository.abandon_goal, draft.goal_id, draft.reason)
        elif draft.action == "steer_work" and draft.intent_id:
            applied = await __import__("asyncio").to_thread(
                self.repository.steer_intent, draft.intent_id, draft.message)
        elif draft.action == "kill_work" and draft.intent_id:
            applied = await __import__("asyncio").to_thread(
                self.repository.kill_intent, draft.intent_id, draft.reason)
        if applied and self.notify is not None:
            self.notify(draft.action)
        return draft