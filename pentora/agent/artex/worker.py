"""ARTEX 风格 Worker：Engine 已认领一个 Intent 后，多轮观察并写回 Fact。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from pentora.agent.artex.models import WorkerAnswerDraft, WorkerInput, WorkerResult, thaw
from pentora.agent.artex.repository import ArtexError
from pentora.agent.artex.tools import ToolRegistry
from pentora.agent.core.models import CallContext, CoreError, TurnInput
from pentora.agent.core.prompt import PromptTemplate
from pentora.agent.core.session import AgentSession, SessionScope
from pentora.llm.models import LLMError


WORKER_TEMPLATE = PromptTemplate(
    "artex_worker", "v2",
    """你是任务内的 Worker。Engine 已经把一个 Intent 交给你，你的唯一职责是：在授权范围内完成这一个 Intent，把可复核的产出写回，然后停止；不要认领新工作，不要证明或改变 Goal 状态。
你必须阅读 intent_id、summary、payload、context 和 observations：context.parents 是已确认的上游事实，context.task 是原始目标、说明和操作约束，context.facts 是相关已核验事实，observations 是之前已经执行的观察记录。摘要只是工作方向，父节点实际内容和观察结果才是判断依据；不得编造未在上下文或观察中出现的事实，不得扩大范围。guidance 是人工对当前工作的纠偏指令，必须遵守；与 task 约束冲突时以 task 约束和授权范围为准。
你可以使用只读 observation_tool：action=observe 时在 observation_request 中写清只读请求，下一轮会看到观察结果；工具失败时读取返回的错误并决定重试、改变请求或 review，不要假装观察成功。已有足够可复核观察后 action=answer：summary 只总结观察能够支持的结论，payload_json 必须是与 summary 一致的单层 JSON 对象；evidence_verifier 会检查，未验证输出不能证明 Goal。无法完成时 action=review，写清原因。
遵守最大交互轮数和任务约束；预算耗尽时保留已有观察，不要伪造完成。不要输出 JSON 以外的文本。""",
    max_render_bytes=12000,
)


class WorkerAgent:
    agent_kind = "artex"
    source = "mock"

    def __init__(self, repository, *, source="mock", provider_factory, template=WORKER_TEMPLATE,
                 evidence_verifier=None, observation_tool=None, max_turns=4, transcript_store=None,
                 tool_registry=None, max_tokens=0, max_tool_calls=0, wrapup_margin=0,
                 finding_writer=None, asset_writer=None, max_model_retries=2):
        self.repository = repository
        self.source = source
        self.provider_factory = provider_factory
        self.template = template
        self.evidence_verifier = evidence_verifier
        self.observation_tool = observation_tool
        self.max_turns = max_turns
        self.transcript_store = transcript_store
        if tool_registry is None and observation_tool is not None:
            tool_registry = ToolRegistry(repository)
            tool_registry.register("observe", observation_tool)
        self.tool_registry = tool_registry
        self.finding_writer = finding_writer
        self.asset_writer = asset_writer
        self.max_tokens = max_tokens
        self.max_tool_calls = max_tool_calls
        self.wrapup_margin = wrapup_margin
        self.max_model_retries = max_model_retries

    async def _run_model_turn(self, session, turn):
        """对临时模型错误做有限重试；无效输出/协议错误交给外层结算。"""
        for attempt in range(self.max_model_retries + 1):
            attempt_turn = turn
            if attempt:
                # 失败请求已被 Session 记录去重；重试必须使用唯一 request_id。
                ctx = CallContext(f"{turn.context.request_id}.r{attempt}",
                                  deadline=turn.context.deadline)
                attempt_turn = TurnInput(
                    turn.text, ctx, dict(turn.template_vars), turn.mock_call, turn.output,
                    turn.max_output_tokens, turn.turn_id)
            try:
                return await session.run_turn(attempt_turn)
            except LLMError as exc:
                if getattr(exc, "code", "") not in ("timeout", "transport", "rate_limited") or attempt >= self.max_model_retries:
                    raise
                await asyncio.sleep(min(0.1 * (attempt + 1), 0.5))

    async def execute(self, item: WorkerInput) -> WorkerResult:
        """只执行 Engine 传入的已认领 Intent；预算/成果状态属于本次执行。"""
        request_id = f"worker-{item.intent_id}-{uuid4().hex}"
        scope = SessionScope(
            namespace="artex", owner_id=f"worker-{item.intent_id}",
            conversation_id=f"task-{self.repository.task_id}-run-{self.repository.run_id}-intent-{item.intent_id}",
            task_id=self.repository.task_id, exploration_id=self.repository.exploration_id,
            role="worker", run_id=self.repository.run_id, work_id=item.intent_id, source=self.source,
            template_id=self.template.template_id, template_version=self.template.version,
        )
        observations = await asyncio.to_thread(self.repository.observations, item.intent_id)
        fact_ids = []
        finding_count = asset_count = 0
        used_tokens = used_tool_calls = observed_count = 0
        budget_reason = ""
        context = await asyncio.to_thread(self.repository.context_for_intent, item.intent_id)
        last_steer_id = 0
        last_observation_activity_id = None

        def make_result(state, reason, evidence_id=None):
            counts = {"observations": len(observations), "observed": observed_count,
                      "facts": len(fact_ids) + (1 if evidence_id is not None else 0),
                      "findings": finding_count, "assets": asset_count,
                      "tool_calls": used_tool_calls}
            return WorkerResult(state, reason, evidence_id=evidence_id,
                                observations=len(observations), observed=observed_count,
                                write_counts=counts,
                                fact_ids=tuple([*fact_ids, *([evidence_id] if evidence_id is not None else [])]))

        async def blocked(reason):
            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                         "blocked", reason)
            if not ok:
                raise ArtexError("claim_lost")
            return make_result("blocked", reason)

        async def feedback(request, error, extra=None):
            entry = {"request": request, "error": error}
            if extra:
                entry.update(extra)
            activity_id = await asyncio.to_thread(
                self.repository.record_observation, item.intent_id, request, entry, item.token)
            entry["activity_id"] = activity_id
            observations.append(entry)

        def resolve_verdict(verdict):
            provenance, confidence, activity_id = "model", "unverified", None
            if isinstance(verdict, dict) and verdict.get("accepted") is True:
                provenance = str(verdict.get("provenance", "observed"))
                confidence = str(verdict.get("confidence", "observed"))
                if type(verdict.get("provenance_activity_id")) is int:
                    activity_id = verdict["provenance_activity_id"]
            if activity_id is None:
                activity_id = last_observation_activity_id
            if provenance == "observed" and confidence == "observed":
                if type(activity_id) is not int or activity_id <= 0:
                    provenance, confidence, activity_id = "model", "unverified", None
            return provenance, confidence, activity_id

        try:
            async with self.provider_factory(None, request_id) as provider:
                if self.transcript_store is not None:
                    try:
                        session = await AgentSession.restore(
                            scope, provider, self.template, store=self.transcript_store,
                            max_turns_per_run=(self.max_turns + 1) * (self.max_model_retries + 1))
                    except CoreError as exc:
                        if exc.code != "history_unavailable":
                            raise
                        session = await AgentSession.create(
                            scope, provider, self.template, store=self.transcript_store,
                            max_turns_per_run=(self.max_turns + 1) * (self.max_model_retries + 1))
                else:
                    session = await AgentSession.create(scope, provider, self.template,
                                                         max_turns_per_run=(self.max_turns + 1) * (self.max_model_retries + 1))
                async with session:
                    # 预算或普通轮数到达上限后，额外允许一个只可 answer/review 的 wrap-up 轮。
                    for turn in range(self.max_turns + 1):
                        pre_budget_blocked = (
                            (self.max_tokens and used_tokens + self.wrapup_margin >= self.max_tokens)
                            or (self.max_tool_calls and used_tool_calls >= self.max_tool_calls))
                        if pre_budget_blocked:
                            budget_reason = budget_reason or "worker_budget_exhausted"
                        wrapup_turn = turn >= self.max_turns or pre_budget_blocked
                        updates = await asyncio.to_thread(self.repository.steer_updates,
                                                          item.intent_id, last_steer_id)
                        guidance = [u["message"] for u in updates]
                        if updates:
                            last_steer_id = updates[-1]["id"]
                        prompt_data = {
                            "intent_id": item.intent_id, "summary": item.summary,
                            "payload": item.payload, "context": context,
                            "observations": observations, "guidance": guidance, "turn": turn + 1,
                            "max_turns": self.max_turns,
                            "wrapup": bool(wrapup_turn or budget_reason),
                        }
                        if prompt_data["wrapup"]:
                            prompt_data["wrapup_instruction"] = (
                                "预算或轮次已到上限，本轮只能 answer 或 review；"
                                "请保存已有观察与成果并给出最终摘要或请求复核，"
                                "不得再请求 observe、record_fact、record_finding 或 record_asset。")
                        prompt = json.dumps(prompt_data, ensure_ascii=False, separators=(",", ":"))
                        result = await self._run_model_turn(
                            session, TurnInput(prompt, CallContext(f"{request_id}.{turn}"),
                                               output=WorkerAnswerDraft))
                        usage = result.response.usage
                        used_tokens += (usage.input_tokens or 0) + (usage.output_tokens or 0)
                        draft = WorkerAnswerDraft.model_validate(thaw(result.response.parsed))

                        # 所有非收尾动作共用同一预算准入；已耗尽时进入 wrap-up，仅允许 answer/review。
                        budget_blocked = pre_budget_blocked or (
                            (self.max_tokens and used_tokens + self.wrapup_margin >= self.max_tokens)
                            or (self.max_tool_calls and used_tool_calls >= self.max_tool_calls))
                        if (budget_blocked or wrapup_turn) and draft.action not in ("answer", "review"):
                            if budget_blocked:
                                budget_reason = "worker_budget_exhausted"
                            if not any(o.get("request") in ("worker_budget", "worker_wrapup")
                                       for o in observations):
                                await feedback("worker_budget" if budget_blocked else "worker_wrapup",
                                               budget_reason or "worker_turn_limit")
                            continue

                        if draft.action == "observe":
                            if self.tool_registry is None:
                                return await blocked("observation_unavailable")
                            used_tool_calls += 1
                            tool_result = await asyncio.to_thread(
                                self.tool_registry.call, "observe", draft.observation_request, item)
                            if tool_result.status != "success":
                                await feedback(draft.observation_request,
                                               tool_result.error or "observation_failed",
                                               {"call_id": tool_result.call_id})
                                continue
                            observation = tool_result.output
                            activity_id = await asyncio.to_thread(
                                self.repository.record_observation, item.intent_id,
                                draft.observation_request, observation, item.token)
                            observed_count += 1
                            last_observation_activity_id = activity_id
                            observations.append({"activity_id": activity_id,
                                                 "request": draft.observation_request,
                                                 "observation": observation})
                            continue

                        if draft.action == "record_fact":
                            try:
                                working = json.loads(draft.payload_json)
                            except (TypeError, ValueError):
                                await feedback("record_fact", "invalid_json")
                                continue
                            if not isinstance(working, dict):
                                await feedback("record_fact", "invalid_payload")
                                continue
                            verdict = None
                            if self.evidence_verifier is not None:
                                verdict = await asyncio.to_thread(
                                    self.evidence_verifier, item, draft.summary, working, observations)
                            provenance, confidence, provenance_activity_id = resolve_verdict(verdict)
                            fact_id = await asyncio.to_thread(
                                self.repository.write_working_fact, item.intent_id, item.token,
                                draft.summary, working, self.source, provenance, confidence, observations,
                                provenance_activity_id)
                            fact_ids.append(fact_id)
                            continue

                        if draft.action in ("record_finding", "record_asset"):
                            try:
                                body = json.loads(draft.payload_json)
                            except (TypeError, ValueError):
                                await feedback(draft.action, "invalid_json")
                                continue
                            if not isinstance(body, dict):
                                await feedback(draft.action, "invalid_payload")
                                continue
                            writer = self.finding_writer if draft.action == "record_finding" else self.asset_writer
                            if writer is None:
                                await feedback(draft.action, "writer_unavailable")
                                continue
                            try:
                                written = await asyncio.to_thread(writer, item, draft.summary, body)
                            except Exception:
                                await feedback(draft.action, "write_failed")
                                continue
                            if draft.action == "record_finding":
                                finding_count += 1
                            else:
                                asset_count += 1
                            activity_id = await asyncio.to_thread(
                                self.repository.record_observation, item.intent_id, draft.action,
                                {"written": written}, item.token)
                            observations.append({"activity_id": activity_id,
                                                 "request": draft.action, "written": written})
                            continue

                        if draft.action == "review":
                            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                                         "blocked", draft.reason or "worker_review")
                            if not ok:
                                raise ArtexError("claim_lost")
                            return make_result("blocked", "worker_review")

                        try:
                            payload = json.loads(draft.payload_json)
                        except (TypeError, ValueError):
                            await feedback("answer", "invalid_json")
                            continue
                        if not isinstance(payload, dict):
                            await feedback("answer", "invalid_payload")
                            continue
                        verdict = None
                        if self.evidence_verifier is not None:
                            verdict = await asyncio.to_thread(
                                self.evidence_verifier, item, draft.summary, payload, observations)
                        provenance, confidence, provenance_activity_id = resolve_verdict(verdict)
                        verified = provenance == "observed" and confidence == "observed"
                        fact_id = await asyncio.to_thread(
                            self.repository.write_fact, item.intent_id, item.token,
                            draft.summary, payload, self.source, provenance, confidence, observations,
                            "done" if verified else "blocked",
                            "" if verified else "unverified_evidence",
                            provenance_activity_id)
                        return make_result("done" if verified else "blocked",
                                           "worker_done" if verified else "unverified_evidence",
                                           fact_id)
        except asyncio.CancelledError:
            # 取消/stop/heartbeat 失租无法正常返回 WorkerResult；把已有成果写入结算活动，
            # Engine 在取消收口时读取该活动，避免统计丢失。
            try:
                await asyncio.shield(asyncio.to_thread(
                    self.repository.record_budget_settlement, "worker", "worker_cancelled",
                    {"tokens": used_tokens, "tool_calls": used_tool_calls},
                    {"observations": len(observations), "facts": len(fact_ids),
                     "findings": finding_count, "assets": asset_count}, item.intent_id))
            finally:
                raise
        except ArtexError as exc:
            # 业务错误若仍持有 claim，则结算并返回已有统计；claim 已丢失则继续传播。
            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                         "blocked", exc.code)
            if not ok:
                raise
            await asyncio.to_thread(
                self.repository.record_budget_settlement, "worker", exc.code,
                {"tokens": used_tokens, "tool_calls": used_tool_calls},
                {"observations": len(observations), "facts": len(fact_ids),
                 "findings": finding_count, "assets": asset_count}, item.intent_id)
            return make_result("blocked", exc.code)
        except Exception as exc:
            # 异常退出也保留本次已写成果与预算结算，再交给 Engine 按 worker_result 收口。
            reason = "worker_execution_error"
            await asyncio.to_thread(
                self.repository.record_budget_settlement, "worker", reason,
                {"tokens": used_tokens, "tool_calls": used_tool_calls, "error": type(exc).__name__},
                {"observations": len(observations), "facts": len(fact_ids),
                 "findings": finding_count, "assets": asset_count}, item.intent_id)
            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                         "blocked", reason)
            if not ok:
                raise ArtexError("claim_lost")
            return make_result("blocked", reason)

        reason = budget_reason or "worker_turn_limit"
        await asyncio.to_thread(
            self.repository.record_budget_settlement, "worker", reason,
            {"tokens": used_tokens, "tool_calls": used_tool_calls},
            {"observations": len(observations), "facts": len(fact_ids),
             "findings": finding_count, "assets": asset_count}, item.intent_id)
        if reason in ("worker_turn_limit", "worker_budget_exhausted"):
            ok = await asyncio.to_thread(self.repository.settle, item.intent_id, item.token,
                                         "exhausted", reason)
            if not ok:
                raise ArtexError("claim_lost")
            return make_result("exhausted", reason)
        return await blocked(reason)
