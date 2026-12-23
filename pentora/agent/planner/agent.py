"""本地合成文档的短会话规划与固定结果反馈。"""

import asyncio
import json
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Event
from uuid import uuid4

from pentora.agent.core import AgentSession, ContextPolicy, CoreError, SessionScope, TurnInput
from pentora.engine.models import AuthorizationRevoked, CheckResult, PlanDecision
from pentora.llm import CallContext, LLMError
from pentora.tasks.lifecycle import Conflict, UnauthorizedScope

from .models import DocumentCatalog, PlanDraft, Snapshot, validate
from .prompt import TEMPLATE, message


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def database_call(fn, *args):
    # 取消不能强制终止同步数据库线程。等待其提交或回滚后才交还运行名额。
    cancelled = Event()
    job = asyncio.create_task(asyncio.to_thread(fn, cancelled, *args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        cancelled.set()
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not job.cancelled():
            job.exception()
        raise


@contextmanager
def document_transaction(goals, catalog, cancelled):
    with goals.tasks.run_transaction(goals.task_id, goals.run_id) as (conn, config):
        profile, args, _, rows, _ = goals.inputs_in(conn, config)
        refs = goals.references
        if (not rows or tuple((g.text, g.category) for g in refs) !=
                tuple((i.text, i.category) for i in catalog.items)):
            raise Conflict("catalog mismatch")
        manifest = asdict(catalog)
        if catalog.tools is None and catalog.edition == "seasons":
            # 原目录的身份摘要在历史回读时保持不变。
            manifest.pop("tools")
            manifest.pop("edition")
        identity = dict(task_id=goals.task_id, exploration_id=goals.exploration_id, run_id=goals.run_id,
                        catalog=digest(manifest), goals=args[-1], template=TEMPLATE.version)
        plans, work, facts, marker = goals.graph.planning_snapshot_in(conn, identity)
        if not work.keys() <= {item.key for item in catalog.items}:
            raise Conflict("unknown document")
        for item, ref in zip(catalog.items, refs):
            if item.key in work:
                payload = work[item.key]["payload"]
                if (payload["goal_id"] != ref.node_id or payload["version"] != catalog.version
                        or payload["parents"] != [facts[k]["id"] for k in item.requires]
                        or payload["run_id"] != goals.run_id):
                    raise Conflict("wrong work reference")
            if item.key in facts:
                if catalog.version == "document-v2":
                    from pentora.agent.worker.documents import verify
                    verify(goals, conn, identity, catalog, item.key, work[item.key], facts, plans)
                elif facts[item.key]["payload"]["result"] != catalog.result(item.key):
                    raise Conflict("wrong document result")
        yield conn, profile, identity, plans, work, facts, marker
        if cancelled.is_set():
            raise Conflict("cancelled")


class MockDocumentWorker:
    """固定内存样本，无外部资源或可执行参数。"""

    def __init__(self, goals, catalog):
        self.goals, self.catalog = goals, catalog

    def _save(self, cancelled, work_id):
        with document_transaction(self.goals, self.catalog, cancelled) as data:
            conn, _, identity, plans, work, facts, _ = data
            if not plans or work_id not in plans[-1][1]["ids"]:
                raise Conflict("unknown batch")
            key, = [k for k, node in work.items() if node["id"] == work_id]
            if key in facts:
                raise Conflict("already executed")
            self.goals.graph.record_document_result_in(conn, identity, work[key], self.catalog.result(key))

    async def check(self, work_id):
        if type(work_id) is not int:
            raise Conflict("invalid work")
        try:
            await database_call(self._save, work_id)
        except UnauthorizedScope:
            raise AuthorizationRevoked from None
        return CheckResult(work_id, 1)


class PlannerAgent:
    retry_delays = (1, 4)
    wait_seconds = 30

    def __init__(self, goals, catalog, *, source, provider_factory, policy=ContextPolicy()):
        if (source not in ("mock", "openai") or type(catalog) is not DocumentCatalog
                or goals.case.constraints != (("deny", "禁止修改原件"),)
                or tuple(s[0] for s in goals.case.scopes) != ("合成文档库",)):
            raise ValueError("invalid document configuration")
        self.goals, self.catalog = goals, catalog
        self.provider_factory, self.source, self.policy = provider_factory, source, policy
        self.phase, self.error, self.loop = "idle", "", None
        self.rounds = 0
        self.usage = {}
        self._due_at = 0.0

    def confirm_version(self):
        """受控夹具在运行期间确认当前版本，未提供 HTTP 入口。"""
        if not self.catalog.needs_marker:
            raise Conflict("unexpected marker")
        with document_transaction(self.goals, self.catalog, Event()) as data:
            self.goals.graph.document_marker_in(data[0], data[2])

    def _read(self, cancelled):
        with document_transaction(self.goals, self.catalog, cancelled) as data:
            _, profile, identity, plans, work, facts, marker = data
            if work.keys() != facts.keys():
                raise Conflict("unconfirmed results")
            values = tuple(facts[i.key]["payload"]["result"] if i.key in facts else ""
                           for i in self.catalog.items)
            fingerprint = digest([identity, facts, marker])
            receipt, last = plans[-1] if plans else (0, {})
            if last.get("kind") in ("review", "finish"):
                raise Conflict("closed plan")
            due = datetime.fromisoformat(last["next"]).timestamp() if last.get("next") else 0
            return Snapshot(fingerprint, values, marker, len(plans),
                            sum(bool(m["request_id"]) for _, m in plans), last.get("state", ""),
                            last.get("failures", 0), fingerprint == last.get("fingerprint"), due, receipt), profile, identity

    def _commit(self, cancelled, meta, keys):
        with document_transaction(self.goals, self.catalog, cancelled) as data:
            conn, _, identity, plans, work, facts, marker = data
            if (identity != meta["identity"] or meta["round"] != len(plans)+1 or work.keys() != facts.keys()
                    or meta["fingerprint"] != digest([identity, facts, marker])):
                raise Conflict("planning input changed")
            refs = {i.key: (i, r) for i, r in zip(self.catalog.items, self.goals.references)}
            items = []
            for key in keys:
                item, ref = refs[key]
                items.append(dict(key=key, goal_id=ref.node_id, run_id=self.goals.run_id,
                                  version=self.catalog.version, source="mock",
                                  parents=[facts[k]["id"] for k in item.requires]))
            self.goals.graph.commit_plan_in(conn, meta, items)

    def _verify(self, cancelled, meta, keys):
        with document_transaction(self.goals, self.catalog, cancelled) as data:
            _, _, _, plans, work, _, _ = data
            if not plans or plans[-1][1] != dict(meta, ids=[work[k]["id"] for k in keys]):
                raise Conflict("unverified plan")
            return plans[-1][0], tuple(plans[-1][1]["ids"])

    async def _request(self, snapshot, profile, request_id):
        if self.source == "openai" and (not profile or profile["format"] != "openai"):
            raise Conflict("model configuration")
        try:
            counts = await asyncio.to_thread(self.goals.assets.counts, self.goals.task_id)
        except Exception:
            counts = {}
        text = message(snapshot, self.catalog, counts, self.policy.max_input_bytes)
        scope = SessionScope(namespace="documents", owner_id="planner", role="planner",
                             task_id=self.goals.task_id, exploration_id=self.goals.exploration_id,
                             run_id=self.goals.run_id, conversation_id=request_id, source=self.source,
                             template_id=TEMPLATE.template_id, template_version=TEMPLATE.version)
        async with self.provider_factory(profile, request_id) as provider:
            if (provider.config.profile_id != self.goals.config.llm_profile_id
                    or (profile and profile["model"] != provider.config.model)):
                raise Conflict("profile changed")
            async with await AgentSession.create(scope, provider, TEMPLATE, policy=self.policy) as session:
                result = await session.run_turn(TurnInput(text, CallContext(request_id), output=PlanDraft))
                self.usage[request_id] = asdict(result.response.usage)
                return result.response.parsed

    async def _decide(self, snap, profile):
        delay, failures, request_id, keys = 0, 0, "", ()
        if snap.same_input and snap.progress == "waiting":
            if snap.failures >= 3:
                return "review", (), "wait_limit", 0, 3, ""
            return "wait", (), "pending", self.wait_seconds, snap.failures+1, ""
        if snap.attempts >= 12:
            return "review", (), "request_limit", 0, 0, ""
        request_id = uuid4().hex
        self.phase = "requesting"
        try:
            draft = await self._request(snap, profile, request_id)
            self.phase = "validating"
            if (draft["decision"] == "dispatch" and draft["reason_code"] == "ready"
                    and not draft["items"] and not draft["result_refs"] and not draft["wait_refs"]
                    and snap.ready(self.catalog)):
                if snap.same_input and snap.progress == "stalled":
                    return "review", (), "no_progress", 0, 2, request_id
                return "retry", (), "no_progress", self.retry_delays[0], 1, request_id
            kind, keys = validate(draft, snap, self.catalog)
            reason = draft["reason_code"]
            if kind == "wait":
                delay = self.wait_seconds
        except LLMError as exc:
            self.usage[request_id] = asdict(exc.usage)
            reason, kind = exc.code, "review"
            if reason in ("rate_limited", "timeout", "transport", "upstream"):
                failures = (snap.failures if snap.same_input and snap.progress == "retrying" else 0)+1
                if failures <= len(self.retry_delays):
                    kind, delay = "retry", self.retry_delays[failures-1]
        except (ValueError, CoreError):
            kind, reason = "review", "invalid_candidate"
        return kind, keys, reason, delay, failures, request_id

    async def plan(self, event, goals):
        loop = asyncio.get_running_loop()
        if (self.phase != "idle" or self.loop not in (None, loop) or event.run_id != self.goals.run_id
                or goals != tuple(ref.text for ref in self.goals.references)):
            raise Conflict("invalid planning invocation")
        self.phase, self.loop = "reading", loop
        try:
            snap, profile, identity = await database_call(self._read)
            # 重复通知只能缩短剩余等待，进程内使用单调时钟，不受墙钟回拨影响。
            remaining = self._due_at - loop.time()
            if snap.same_input and snap.due and remaining > 0:
                kind = "wait" if snap.progress == "waiting" else "retry"
                return PlanDecision(kind, event.run_id, snap.round_no, snap.receipt_id,
                                    delay_seconds=remaining)
            kind, keys, reason, delay, failures, request_id = await self._decide(snap, profile)
            state = dict(dispatch="active", wait="waiting", retry="retrying", review="needs_attention",
                         finish="active")[kind]
            if kind == "retry" and reason == "no_progress":
                state = "stalled"
            self._due_at = loop.time()+delay
            due = datetime.now(timezone.utc)+timedelta(seconds=delay) if delay else None
            meta = dict(identity=identity, round=snap.round_no+1, decision_id=uuid4().hex, kind=kind,
                        request_id=request_id, usage=self.usage.get(request_id), source=self.source,
                        fingerprint=snap.fingerprint, state=state, failures=failures, reason=reason,
                        next=due.isoformat() if due else None, ids=[])
            self.phase = "committing"
            try:
                await database_call(self._commit, meta, keys)
            except (Conflict, UnauthorizedScope):
                raise
            except Exception:
                # 提交回执可能丢失。只读回原决定，不重发请求或补写工作。
                pass
            self.phase = "verifying"
            receipt, ids = await database_call(self._verify, meta, keys)
            self.rounds = meta["round"]
            if kind == "review":
                self.error = reason
            if delay:
                delay = max(0.000001, self._due_at-loop.time())
            return PlanDecision(kind, event.run_id, self.rounds, receipt, ids, delay, reason)
        except UnauthorizedScope:
            self.error = "authorization_revoked"
            raise AuthorizationRevoked from None
        except asyncio.CancelledError:
            self.error = "cancelled"
            raise
        except Exception:
            self.error = "commit_unknown" if self.phase == "verifying" else "planning_failed"
            raise
        finally:
            self.phase = "idle" if not self.error else "closed"
