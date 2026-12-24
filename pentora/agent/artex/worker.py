"""ARTEX 风格 Worker：Engine 已认领一个 Intent 后，多轮观察并写回 Fact。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from pentora.agent.artex.models import WorkerAnswerDraft, WorkerInput, WorkerResult, thaw
from pentora.agent.artex.repository import ArtexError
from pentora.agent.core.models import CallContext, CoreError, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope


WORKER_TEMPLATE = PromptTemplate(
    "artex_worker", "v1",
    """你是 Worker，只执行当前这一个 Intent，不得认领新工作、不得判断 Goal 是否完成。
你可以先通过 observation_request 请求只读观察；观察结果会进入下一轮上下文。
看到足够观察后 action=answer：summary 用一句话说明结论，payload_json 必须是单层 JSON 对象字符串。
无法完成时 action=review，并填写 reason。不要输出 Intent 编号之外的目标或工具动作。
没有实际观察的结论只能作为未验证模型候选，不能证明 Goal。""",
)


class WorkerAgent:
    agent_kind = "artex"
    source = "mock"

    def __init__(self, repository, *, source="mock", provider_factory, template=WORKER_TEMPLATE,
                 evidence_verifier=None, observation_tool=None, max_turns=4, transcript_store=None):
        self.repository = repository
        self.source = source
        self.provider_factory = provider_factory
        self.template = template
        self.evidence_verifier = evidence_verifier
        self.observation_tool = observation_tool
        self.max_turns = max_turns
        self.transcript_store = transcript_store

    async def execute(self, item: WorkerInput) -> WorkerResult:
        """只执行 Engine 传入的已认领 Intent；不调用 claim。"""
        request_id = f"worker-{item.intent_id}-{uuid4().hex}"
        scope = SessionScope(
            namespace="artex", owner_id=f"worker-{item.intent_id}",
            conversation_id=f"task-{self.repository.task_id}-run-{self.repository.run_id}-intent-{item.intent_id}",
            task_id=self.repository.task_id, exploration_id=self.repository.exploration_id,
            role="worker", run_id=self.repository.run_id, work_id=item.intent_id, source=self.source,
            template_id=self.template.template_id, template_version=self.template.version,
        )
        observations = await asyncio.to_thread(self.repository.observations, item.intent_id)
        context = await asyncio.to_thread(self.repository.context_for_intent, item.intent_id)
        async with self.provider_factory(None, request_id) as provider:
            if self.transcript_store is not None:
                try:
                    session = await AgentSession.restore(
                        scope, provider, self.template, store=self.transcript_store,
                        max_turns_per_run=self.max_turns)
                except CoreError as exc:
                    if exc.code != "history_unavailable":
                        raise
                    session = await AgentSession.create(
                        scope, provider, self.template, store=self.transcript_store,
                        max_turns_per_run=self.max_turns)
            else:
                session = await AgentSession.create(scope, provider, self.template,
                                                     max_turns_per_run=self.max_turns)
            async with session:
                for turn in range(self.max_turns):
                    prompt = json.dumps(
                        {"intent_id": item.intent_id, "summary": item.summary, "payload": item.payload,
                         "context": context, "observations": observations},
                        ensure_ascii=False, separators=(",", ":"),
                    )
                    result = await session.run_turn(TurnInput(
                        prompt, CallContext(f"{request_id}.{turn}"), output=WorkerAnswerDraft))
                    draft = WorkerAnswerDraft.model_validate(thaw(result.response.parsed))
                    if draft.action == "observe":
                        if self.observation_tool is None:
                            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                                         "blocked", "observation_unavailable")
                            if not ok:
                                raise ArtexError("claim_lost")
                            return WorkerResult("blocked", "observation_unavailable")
                        try:
                            observation = await asyncio.to_thread(self.observation_tool,
                                                                  draft.observation_request, item)
                        except Exception:
                            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                                         "blocked", "observation_failed")
                            if not ok:
                                raise ArtexError("claim_lost")
                            return WorkerResult("blocked", "observation_failed")
                        observations.append({"request": draft.observation_request,
                                             "observation": observation})
                        await asyncio.to_thread(self.repository.record_observation,
                                                item.intent_id, draft.observation_request, observation)
                        continue
                    if draft.action == "review":
                        ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                                     "blocked", draft.reason or "worker_review")
                        if not ok:
                            raise ArtexError("claim_lost")
                        return WorkerResult("blocked", "worker_review")
                    try:
                        payload = json.loads(draft.payload_json)
                    except (TypeError, ValueError):
                        raise ArtexError("invalid_worker_payload") from None
                    if not isinstance(payload, dict):
                        raise ArtexError("invalid_worker_payload")
                    provenance, confidence = "model", "unverified"
                    if self.evidence_verifier is not None:
                        verdict = await asyncio.to_thread(
                            self.evidence_verifier, item, payload, observations)
                        if isinstance(verdict, dict) and verdict.get("accepted") is True:
                            provenance = str(verdict.get("provenance", "observed"))
                            confidence = str(verdict.get("confidence", "observed"))
                    verified = provenance == "observed" and confidence == "observed"
                    fact_id = await asyncio.to_thread(
                        self.repository.write_fact, item.intent_id, item.token,
                        draft.summary, payload, self.source, provenance, confidence, observations,
                        "done" if verified else "blocked",
                        "" if verified else "unverified_evidence")
                    return WorkerResult("done" if verified else "blocked",
                                        "worker_done" if verified else "unverified_evidence",
                                        evidence_id=fact_id)
        ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                     "blocked", "worker_turn_limit")
        if not ok:
            raise ArtexError("claim_lost")
        return WorkerResult("blocked", "worker_turn_limit")