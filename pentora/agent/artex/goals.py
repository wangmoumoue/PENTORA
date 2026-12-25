"""ARTEX 风格 Goals：先提取操作约束，再分解最终可验证目标。"""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from pentora.agent.artex.models import thaw
from pentora.agent.core.models import CallContext, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope
from pentora.llm.models import LLMError


class GoalProviderUnavailable(RuntimeError):
    """No LLM provider is configured for goal decomposition; caller should fallback."""


class _Draft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class GoalItemDraft(_Draft):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    vulnclass: Annotated[str, StringConstraints(max_length=100)]


class ConstraintDraft(_Draft):
    kind: Literal["allow", "deny"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class ScopeDraft(_Draft):
    kind: Literal["root_domain", "subdomain", "ip", "cidr"]
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    reason: Annotated[str, StringConstraints(max_length=500)]


class GoalsDraft(_Draft):
    constraints: Annotated[list[ConstraintDraft], Field(max_length=16)]
    scopes: Annotated[list[ScopeDraft], Field(max_length=16)]
    goals: Annotated[list[GoalItemDraft], Field(max_length=8)]
    reason: Annotated[str, StringConstraints(max_length=500)]


GOALS_TEMPLATE = PromptTemplate(
    "artex_goals", "v2",
    """你是任务目标分解器，只产出结构化目标数据，不规划攻击步骤，不创建 Intent，不执行工作，也不得标记 Goal 完成。

第一步：从“任务目标/任务说明”中提取操作约束。只登记原文明确写出的允许/禁止规则，不得发明：
- kind=deny：禁止的操作（如禁止端口扫描、禁止写入/删除、禁止暴力破解、不要触碰某个子域）。
- kind=allow：明确允许或限定的操作范围（如仅被动信息收集、仅测试某个域名）。
- 约束必须自包含并写入具体目标值，不能使用“当前目标/当前端口/该站点”等指代词；例如目标是 https://abc.example.net 时写“仅测试 abc.example.net”。
- 原文没有明确约束时不输出 constraints。类型不确定时使用 deny（更保守）。
- task.constraints 中已有约束不要重复输出；constraints 只放本次新提取的约束。
约束不是目标，也不是攻击步骤。

第二步：把用户目标拆成少量最终交付物/可验证结果：
- 不是 Goal：信息收集、端口/端点扫描、漏洞分析或验证过程、攻击步骤、利用手段、结果验证步骤。
- 用户只有一个最终目标时输出一条；多个相互独立的最终交付物才分别列出。
- vulnclass 仅在能映射明确漏洞类别时填写；信息收集/业务逻辑目标留空字符串。
- 不得编造用户未提及的目标。
- 不得扩大用户范围或添加未授权目标。

第三步（资产范围提议）：只从任务目标/说明中提取原文明确写出的测试资产范围：
- 用户给出 URL 或带主机名的地址（如 https://abc.example.net/path）→ 使用其完整主机名，kind=subdomain，value=abc.example.net，不得缩减为根域；
- 只有裸根域（如 example.com）或明确说“整个站点/全部子域”→ kind=root_domain；
- 裸 IP → kind=ip；网段 → kind=cidr；
- 不登记 company 范围；不得编造/推断未提到的域名或 IP；reason 简述依据原句；
- 原文没有明确资产范围时不输出 scopes。
scopes 只是待审批提议，不是已授权范围；Engine 不会因 scopes 自动扩大授权。

以 JSON 返回，包含 constraints、scopes、goals、reason；goals 至少一条。不要输出 JSON 以外的文本，也不要把 set_goals 等工具名当纯文本输出。""",
    max_render_bytes=12000,
)

GOALS_STRICT_RETRY = (
    "你没有提交任何有效的 goals。请立即按 JSON 结构返回至少一条非空 goals；"
    "不得只返回纯文本说明或空 goals。constraints 可以为空。"
)


class GoalsAgent:
    """一次性 GoalDecomposer：约束提取 → 目标分解 → 严格重试一次。"""

    agent_kind = "artex-goals"
    source = "mock"

    def __init__(self, repository, *, provider_factory, source="mock", template=GOALS_TEMPLATE,
                 max_goal_turns=8):
        self.repository = repository
        self.provider_factory = provider_factory
        self.source = source
        self.template = template
        self.max_goal_turns = max_goal_turns
        self.error = ""
        self.attempts = 0
        self.degraded = False

    async def decompose(self) -> tuple[int, ...]:
        goals, intents, facts = await asyncio.to_thread(self.repository.snapshot)
        if goals and await asyncio.to_thread(self.repository.goals_were_initialized):
            return tuple(g.node_id for g in goals)
        task = await asyncio.to_thread(self.repository.task_context)
        if not str(task.get("goal", "")).strip():
            self.error = "goals_empty_input"
            return ()
        existing_ids = {g.node_id for g in goals}
        request_id = "goals-" + uuid4().hex
        scope = SessionScope(
            namespace="artex", owner_id="goals",
            conversation_id=f"goals-exp-{self.repository.exploration_id}",
            task_id=self.repository.task_id, exploration_id=self.repository.exploration_id,
            role="goals", run_id=self.repository.run_id, source=self.source,
            template_id=self.template.template_id, template_version=self.template.version,
        )
        user_message = "Task goal:\n" + str(task.get("goal", "")).strip()
        if str(task.get("description", "")).strip():
            user_message += ("\n\nTask description (background/scope/engagement notes; "
                             "reference only, do not invent):\n"
                             + str(task.get("description", "")).strip())
        if task.get("constraints"):
            user_message += ("\n\nExisting operation constraints already registered "
                             "(do not duplicate):\n"
                             + json.dumps(task["constraints"], ensure_ascii=False))
        self.attempts = 0
        self.error = ""
        self.degraded = False
        strict_prompt = user_message + "\n\n" + GOALS_STRICT_RETRY
        continuation = (
            "已登记本轮的 constraints/scopes；请继续完成目标分解。"
            "若信息已足够，返回非空 goals；没有新约束时可以返回空 constraints/scopes。")
        try:
            provider_cm = self.provider_factory(None, request_id)
            if provider_cm is None:
                raise GoalProviderUnavailable("no LLM provider configured")
            async with provider_cm as provider:
                # ARTEX 每个 captureRunSession 的 MaxTurns=8：正常阶段 8 轮 + 严格重试阶段 8 轮。
                async with await AgentSession.create(
                        scope, provider, self.template,
                        max_turns_per_run=self.max_goal_turns * 2 + 2) as session:
                    async def run_pass(base_prompt, pass_no):
                        for turn in range(self.max_goal_turns):
                            self.attempts += 1
                            text = base_prompt if turn == 0 else base_prompt + "\n\n" + continuation
                            ctx = CallContext(f"{request_id}.{pass_no}.{turn}")
                            try:
                                result = await session.run_turn(TurnInput(
                                    text, ctx, output=GoalsDraft,
                                ))
                            except LLMError as exc:
                                if getattr(exc, "code", "") in ("invalid_output", "invalid_schema", "protocol"):
                                    # 非法输出视为本轮无有效目标；交由严格重试阶段处理。
                                    return None
                                raise
                            draft = GoalsDraft.model_validate(thaw(result.response.parsed))
                            progressed = False
                            if draft.constraints:
                                added_c = await asyncio.to_thread(
                                    self.repository.add_goal_constraints,
                                    [(c.kind, c.text) for c in draft.constraints])
                                # 重复提交已有约束不构成实际进展，不能继续消耗轮次。
                                progressed = progressed or bool(added_c)
                            if draft.scopes:
                                added_s = await asyncio.to_thread(
                                    self.repository.add_goal_scopes,
                                    [(sc.kind, sc.value, sc.reason) for sc in draft.scopes])
                                progressed = progressed or bool(added_s)
                            if draft.goals:
                                ids = await asyncio.to_thread(
                                    self.repository.set_goals,
                                    [(g.text, g.vulnclass) for g in draft.goals],
                                    initialized=True)
                                self.error = ""
                                return tuple(i for i in ids if i not in existing_ids)
                            # 只提交约束/范围相当于 ARTEX 的 set_constraints/add_task_scope 工具轮，
                            # 继续下一轮；完全没有进展则结束本阶段，进入严格重试。
                            if progressed:
                                continue
                            return None
                        return None

                    ids = await run_pass(user_message, 0)
                    if ids:
                        return ids
                    ids = await run_pass(strict_prompt, 1)
                    if ids:
                        return ids
        except GoalProviderUnavailable:
            # ARTEX: 没有可用 LLM Provider 时，用原始 Goal 文本播种单个 system Goal，
            # 保持任务可恢复；真实模型的结构化契约失败仍然严格失败。
            raw = str(task.get("goal", "")).strip()
            if not raw:
                self.error = "goals_empty_input"
                return ()
            goal_id = await asyncio.to_thread(self.repository.seed_raw_goal, raw)
            self.degraded = True
            self.error = ""
            return (goal_id,)
        self.error = "goals_contract"
        return ()
