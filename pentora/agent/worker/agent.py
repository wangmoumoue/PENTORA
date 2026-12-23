"""仅处理预审文档的会话核对。共享实例不保存任何当前工作的状态。"""

import asyncio
from dataclasses import asdict, dataclass, replace
from time import monotonic
from typing import Callable, TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from pentora.agent.goals import GoalsAgent
    from pentora.agent.planner import DocumentCatalog
    from pentora.findings.service import FindingService

from pentora.agent.core import AgentSession, ContextPolicy, SessionScope, TurnInput
from pentora.agent.core.document_views import Directory, DocumentTools, SUCCESS, parse_choice
from pentora.agent.planner.agent import database_call, digest, document_transaction
from pentora.engine.models import AuthorizationRevoked, CheckResult
from pentora.llm import CallContext
from pentora.tasks.lifecycle import Conflict, UnauthorizedScope

from . import documents as doc


@dataclass(frozen=True)
class WorkContext:
    work_id: int
    key: str
    fingerprint: str
    rows: tuple | None
    profile: dict | None
    conversation: str
    deadline: float | None = None


@dataclass(frozen=True)
class WorkerAgent:
    goals: "GoalsAgent"
    catalog: "DocumentCatalog"
    findings: "FindingService"
    source: str
    provider_factory: Callable
    directory: Directory = Directory()
    policy: ContextPolicy = ContextPolicy()

    def __post_init__(self):
        if (self.catalog.version != "document-v2" or self.source not in ("mock", "openai")
                or type(self.directory) is not Directory or self.directory != self.catalog.tools
                or not callable(self.provider_factory)
                or self.goals.case.scopes != (("合成文档库", "subdomain", doc.HOST),)):
            raise Conflict("invalid document configuration")

    def _transaction(self, cancelled, work_id, ctx=None, delivery=None):
        with document_transaction(self.goals, self.catalog, cancelled) as data:
            conn, profile, identity, plans, work, facts, _ = data
            if not plans or work_id not in plans[-1][1]["ids"]:
                raise Conflict("unknown batch")
            key, = [k for k, n in work.items() if n["id"] == work_id]
            intent = work[key]
            rows = doc.material(self.catalog, key, facts)
            fingerprint = doc.proof(identity, plans[-1][0], intent, rows)
            if ctx and (ctx.fingerprint != fingerprint or ctx.profile != profile):
                raise Conflict("changed document")
            if key in facts:
                receipt = self.goals.graph.document_receipt_in(conn, identity, facts[key]["id"])["receipt"]
                if ctx and receipt["conversation"] != ctx.conversation:
                    raise Conflict("competing delivery")
                return receipt
            if delivery is None:
                return ctx or WorkContext(work_id, key, fingerprint, rows, profile, f"{key}.{uuid4().hex}")
            if cancelled.is_set() or delivery["answer"] != doc.expected(key, rows):
                raise Conflict("invalid delivery")
            if monotonic() >= ctx.deadline:
                raise TimeoutError("document work expired")
            doc.validate_observations(key, rows, delivery, self.directory, work_id)
            asset, candidate = doc.associate(self.goals, self.findings, conn, work_id, delivery["answer"])
            receipt = dict(delivery, asset=asset, candidate=candidate, input=fingerprint,
                           conversation=ctx.conversation, model_source=self.source, data_source="mock")
            receipt["checksum"] = digest(receipt)
            self.goals.graph.record_document_result_in(conn, identity, intent, delivery["answer"], receipt=receipt)
            if monotonic() >= ctx.deadline:
                raise TimeoutError("document work expired")

    async def _read(self, ctx, checkpoint):
        g = self.goals
        item, = [i for i in self.catalog.items if i.key == ctx.key]
        tools = DocumentTools(ctx.work_id, self.directory, doc.view_types(ctx.key), ctx.rows)
        views, limits = tools.views, self.directory.limits
        if not views:
            raise Conflict("no permitted document view")
        scope = SessionScope(namespace="documents", owner_id="worker", role="worker", task_id=g.task_id,
                             run_id=g.run_id, exploration_id=g.exploration_id, work_id=ctx.work_id,
                             source=self.source, conversation_id=ctx.conversation,
                             template_id=doc.TEMPLATE.template_id, template_version=doc.TEMPLATE.version)
        observations, valid, distinct = [], [], set()
        stalled = 0
        async with self.provider_factory(ctx.profile, ctx.conversation) as provider:
            if (provider.config.profile_id != g.config.llm_profile_id
                    or (ctx.profile and ctx.profile["model"] != provider.config.model)
                    or (self.source == "openai" and (not ctx.profile or ctx.profile["format"] != "openai"))):
                raise Conflict("invalid worker profile")
            async with await AgentSession.create(scope, provider, doc.TEMPLATE, policy=self.policy,
                                                 max_turns_per_run=limits.turns) as session:
                for index in range(limits.turns):
                    deadline = await checkpoint(self.directory.limits.work_seconds)
                    text = doc.message(item, views, observations)
                    turn = TurnInput(text, CallContext(f"{ctx.conversation}.{index}", deadline), output=doc.Draft)
                    draft = (await session.run_turn(turn)).response.parsed
                    deadline = await checkpoint(self.directory.limits.work_seconds)
                    if draft["selection"] is None:
                        if (not valid or valid[-1].more
                                or draft["answer"] != doc.expected(ctx.key, ctx.rows)):
                            raise Conflict("unsubstantiated document result")
                        return dict(answer=draft["answer"], usage=asdict(session.snapshot().usage),
                                    audit=doc.audit(observations, views, ctx.work_id))
                    if (index + 1 >= limits.turns or len(observations) >= limits.calls
                            or draft["answer"] is not None):
                        raise Conflict("invalid document turn")
                    selection = parse_choice(dict(draft["selection"]))
                    async with asyncio.timeout_at(deadline):
                        obs = await tools.read(ctx.work_id, selection, tuple(valid))
                    observations.append(obs)
                    # 改名或重试不产生新依据，错误不会推进分页。
                    stalled += 1
                    if obs.status in SUCCESS:
                        valid.append(obs)
                        signature = obs.progress_key()
                        if signature not in distinct:
                            distinct.add(signature)
                            stalled = 0
                    if stalled >= limits.stalled:
                        raise Conflict("document no progress")
        raise Conflict("document turn limit")

    async def check_with_control(self, work_id, checkpoint):
        if type(work_id) is not int or work_id < 1:
            raise Conflict("invalid document id")
        try:
            first_deadline = await checkpoint(self.directory.limits.work_seconds)
            ctx = await database_call(self._transaction, work_id)
            if monotonic() >= first_deadline:
                raise TimeoutError("document input expired")
            if isinstance(ctx, WorkContext):
                delivery = await self._read(ctx, checkpoint)
                ctx = replace(ctx, deadline=await checkpoint(self.directory.limits.work_seconds))
                # 提交确认有可能丢失。无论写入方是否报告成功，都只回读一次，绝不重发。
                try:
                    await database_call(self._transaction, work_id, ctx, delivery)
                except (Conflict, UnauthorizedScope):
                    raise
                except Exception:
                    confirmed = await database_call(self._transaction, work_id, ctx)
                    if isinstance(confirmed, WorkContext):
                        raise
                else:
                    confirmed = await database_call(self._transaction, work_id, ctx)
                if monotonic() >= ctx.deadline:
                    raise TimeoutError("document confirmation expired")
                if not isinstance(confirmed, dict) or any(confirmed[k] != v for k, v in delivery.items()):
                    raise Conflict("unconfirmed delivery")
            return CheckResult(work_id, 1)
        except UnauthorizedScope:
            raise AuthorizationRevoked from None
