"""单次运行的目标初始化。模型阶段不持有业务事务。"""

import asyncio
import json
from dataclasses import asdict
from hashlib import sha256
from threading import Event
from uuid import uuid4

from pentora.agent.core import AgentSession, ContextPolicy, CoreError, MockCall, MockTool, Permission, SessionScope, TurnInput
from pentora.llm import CallContext, LLMError
from pentora.tasks.lifecycle import Conflict, UnauthorizedScope

from .models import DocumentCase, GoalBatchDraft, GoalError, GoalRef, validate_candidates
from .prompt import template_for, user_message


class GoalsAgent:
    def __init__(self, *, task_id, run_id, exploration_id, config, tasks, graph, assets,
                 case: DocumentCase, source, provider_factory, policy=ContextPolicy(), mock_document=None):
        if source not in ("mock", "openai") or not isinstance(case, DocumentCase):
            raise GoalError("invalid_configuration")
        self.task_id, self.run_id, self.exploration_id = task_id, run_id, exploration_id
        self.config, self.tasks, self.graph, self.assets = config, tasks, graph, assets
        self.case, self.source, self.provider_factory = case, source, provider_factory
        if mock_document is not None and (source != "mock" or type(mock_document) is not tuple
                                          or len(mock_document) != 2
                                          or not all(type(v) is str for v in mock_document)):
            raise GoalError("invalid_configuration")
        self.mock_document = mock_document
        self.template = template_for(case)
        self.policy = policy
        self.phase = "new"
        self.error = ""
        self._refs = ()
        self._loop = None
        self._cancelled = Event()
        self._request_id = uuid4().hex
        self.usage = None

    @property
    def references(self):
        if self.phase != "confirmed":
            raise GoalError("unconfirmed_goals")
        return self._refs

    async def _thread(self, fn, *args):
        # 取消等待不能停止已在进行的数据库提交。等待线程退出后再释放运行。
        job = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            self._cancelled.set()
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

    def inputs_in(self, conn, config):
        """在调用方的当前运行事务中复核原始输入及整组目标。"""
        if config != self.config:
            raise GoalError("stale_run")
        task, profile = self.tasks.goal_inputs_in(
            conn, self.task_id, self.run_id, self.exploration_id, config)
        self.case.check(task, config)
        if self.source == "openai" and (not profile or profile["format"] != "openai"):
            raise GoalError("model_configuration")
        identity = (self.task_id, self.run_id, self.exploration_id, task.goal, task.description,
                    config.scope, config.constraints, self.case.scopes, profile, self.template.version)
        digest = sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()
        args = (conn, self.task_id, self.run_id, self.exploration_id, self.source, digest)
        root, rows, receipt = self.graph.goal_batch_in(*args)
        if self._refs and self._references(rows) != self._refs:
            raise GoalError("existing_goals_review")
        return profile, args, root, rows, receipt

    def _transaction(self, expected=None, items=None):
        with self.tasks.run_transaction(self.task_id, self.run_id) as (conn, config):
            profile, args, root, rows, receipt = self.inputs_in(conn, config)
            digest = args[-1]
            snapshot = (digest, root)
            if expected is not None and snapshot != expected:
                raise GoalError("input_changed")
            if items:
                if rows:
                    raise GoalError("concurrent_batch")
                rows = self.graph.initialize_goals_in(
                    *args, root, items, self._request_id, self.template.version, asdict(self.usage))
            if self._cancelled.is_set():
                raise GoalError("cancelled")
            return snapshot, profile, rows, receipt

    def _references(self, rows):
        return tuple(GoalRef(self.task_id, self.run_id, self.exploration_id, row["id"],
                             row["payload"]["ordinal"], row["payload"]["text"],
                             row["payload"]["category"], row["payload"].get("vulnclass", ""),
                             row["content_version"]) for row in rows)

    async def _model(self, profile):
        try:
            counts = await self._thread(self.assets.counts, self.task_id)
        except Exception:
            counts = {}
        text = user_message(self.case, counts)
        if len((self.template.body + text).encode()) > self.policy.max_input_bytes:
            text = user_message(self.case, {})
        scope = SessionScope(namespace="documents", owner_id="goals", task_id=self.task_id,
                             run_id=self.run_id, exploration_id=self.exploration_id, role="goals",
                             conversation_id=self._request_id, source=self.source,
                             template_id=self.template.template_id, template_version=self.template.version)
        options, call = {}, None
        if self.mock_document is not None:
            document_id, title = self.mock_document
            tool = MockTool({document_id: title})
            options = dict(tools=(tool,), permission=Permission(scope, {tool.name}, {document_id}))
            call = MockCall(tool.name, {"document_id": document_id})
        turn = TurnInput(text, CallContext(self._request_id), output=GoalBatchDraft, mock_call=call)
        async with self.provider_factory(profile, self._request_id) as provider:
            if (provider.config.profile_id != self.config.llm_profile_id
                    or (profile and provider.config.model != profile["model"])):
                raise GoalError("model_configuration")
            async with await AgentSession.create(scope, provider, self.template, policy=self.policy, **options) as session:
                result = await session.run_turn(turn)
                self.usage = result.response.usage
                return validate_candidates(result.response.parsed, self.case)

    async def _initialize(self):
        snapshot, profile, rows, _ = await self._thread(self._transaction)
        if rows:
            return self._references(rows)
        items = await self._model(profile)
        try:
            _, _, saved, _ = await self._thread(self._transaction, snapshot, items)
        except (Conflict, UnauthorizedScope, GoalError):
            raise
        except Exception:
            # 连接异常既可能回滚也可能发生在提交后，绝不重发模型或补写。
            saved = None
        try:
            _, _, rows, receipt = await self._thread(self._transaction, snapshot)
        except (Conflict, UnauthorizedScope, GoalError):
            raise
        except Exception:
            raise GoalError("commit_unknown") from None
        if not rows:
            raise GoalError("not_committed")
        refs = self._references(rows)
        if (receipt["request_id"] != self._request_id or (saved and refs != self._references(saved))
                or tuple((r.text, r.category, r.vulnclass) for r in refs)
                != tuple((i["text"], i["category"], i["vulnclass"]) for i in items)):
            raise GoalError("commit_unknown")
        return refs

    async def goals(self) -> tuple[str, ...]:
        loop = asyncio.get_running_loop()
        if self._loop and self._loop is not loop:
            raise GoalError("wrong_loop")
        if self.phase not in ("new", "confirmed"):
            raise GoalError("busy" if self.phase == "running" else "initialization_closed")
        self._loop, self.phase = loop, "running"
        try:
            self._refs = await self._initialize()
            self.phase = "confirmed"
            return tuple(r.text for r in self._refs)
        except asyncio.CancelledError:
            self.phase = self.error = "cancelled"
            raise
        except LLMError as exc:
            self.usage = exc.usage
            self.error = exc.code
        except (GoalError, CoreError) as exc:
            self.error = exc.code
        except UnauthorizedScope:
            self.error = "authorization_revoked"
        except Conflict as exc:
            self.error = "existing_goals_review" if str(exc) == "existing_goals_review" else "graph_conflict"
        except Exception:
            self.error = "initialization_failed"
        self.phase = "review" if self.error.endswith(("review", "unknown")) else "failed"
        raise GoalError(self.error)
