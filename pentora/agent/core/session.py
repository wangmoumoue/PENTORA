"""每次显式受理最多调用一次借用的 Provider。"""

import asyncio
from time import time_ns
from types import MappingProxyType
from uuid import uuid4

from pydantic import ValidationError

from pentora.llm import LLMProvider, OpenAIProvider, LLMError, LLMRequest, Message, TokenUsage
from pentora.llm.mock import MockLLMProvider

from .context import ContextPolicy, build_context
from .memory import SessionSnapshot, history, usage_tracker
from .mock_tool import Lookup, Permission, catalog, lookup
from .models import CoreError, MockReceipt, SessionScope, ToolAudit, TurnInput, TurnRecord, TurnResult
from .prompt import PromptTemplate
from .transcript import TranscriptStore


# 当前两种装配模式的能力白名单。以后接入新的会话工具时独立授权。
_SESSION_MODES = MappingProxyType({
    "mock": (MockLLMProvider, frozenset({"mock_tool", "mock_summary", "mock_store"})),
    "openai": (OpenAIProvider, frozenset({"transcript_store"})),
})


async def _disk(operation, *args):
    # 线程无法随等待协程一起取消。等它实际退出，交给调用方先处理结果再传播取消。
    job = asyncio.create_task(asyncio.to_thread(operation, *args))
    cancelled = False
    while not job.done():
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    try:
        return job.result(), cancelled
    except Exception as exc:
        error = exc if isinstance(exc, CoreError) else CoreError("storage_error")
    if cancelled:
        raise asyncio.CancelledError from error
    raise error


class AgentSession:
    def __init__(self, scope: SessionScope, provider: LLMProvider, template: PromptTemplate, *,
                 store: TranscriptStore | None = None, policy=ContextPolicy(), tools=(),
                 permission=None, max_turns_per_run=1):
        # 按当前会话配置绑定来源。单独控制合成工具和文件能力，避免混用真实请求。
        if not isinstance(scope, SessionScope) or scope.source not in _SESSION_MODES:
            raise CoreError("invalid_session")
        provider_type, capabilities = _SESSION_MODES[scope.source]
        tools = tuple(tools)
        if (type(provider) is not provider_type
                or not isinstance(template, PromptTemplate) or not isinstance(policy, ContextPolicy)
                or (store is not None and not isinstance(store, TranscriptStore))
                or (scope.template_id, scope.template_version) != (template.template_id, template.version)
                or type(max_turns_per_run) is not int or max_turns_per_run < 1
                or (permission is not None and (not isinstance(permission, Permission)
                                                or permission.scope != scope))):
            raise CoreError("invalid_session")
        self._mock_enabled = "mock_tool" in capabilities
        if ((tools or permission) and not self._mock_enabled
                or store and not ({"mock_store", "transcript_store"} & capabilities)
                or policy.mode == "mock_summary" and "mock_summary" not in capabilities):
            raise CoreError("invalid_session")
        self._scope = scope
        self._instance_id = uuid4().hex
        self._loop = asyncio.get_running_loop()
        self._provider = provider
        self._template = template
        self._policy = policy
        self._tools = catalog(tools)
        self._permission = permission or Permission(scope)
        self._store = store
        self._lease = None
        self._limit = max_turns_per_run
        self._accepted = 0
        self._records = ()
        self._index = {}
        self._active = self._closing = None
        self._exit = asyncio.Event()
        self._exit.set()
        self._state = "opening"
        self._error = self._pending = self._final = None

    @property
    def scope(self):
        return self._scope

    @property
    def instance_id(self):
        return self._instance_id

    @classmethod
    async def create(cls, *args, **kwargs):
        return await cls(*args, **kwargs)._open(False)

    @classmethod
    async def restore(cls, *args, **kwargs):
        return await cls(*args, **kwargs)._open(True)

    async def _open(self, restore):
        if restore and self._store is None:
            raise CoreError("history_unavailable")
        if self._store:
            operation = self._store.restore if restore else self._store.create
            self._lease, cancelled = await _disk(operation, self.scope)
            try:
                if cancelled:
                    raise asyncio.CancelledError
                for row in self._lease.records:
                    item = row.mock_projection
                    if item and (item.name not in self._tools or not self._permission.allows(
                            self.scope, item.name, item.document_id)):
                        raise CoreError("history_unavailable")
                self._records = self._lease.records
                self._index = {r.request_id: r for r in self._records}
            except BaseException:
                await _disk(self._store.release, self._lease)
                raise
        self._state = "idle"
        return self

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise CoreError("wrong_loop")

    def history(self):
        self._check_loop()
        return history(self._records)

    def snapshot(self):
        self._check_loop()
        if self._final:
            return self._final
        return SessionSnapshot(
            self._state, self._accepted, len(self._records), bool(self._lease and self._lease.blocked),
            sum(r.outcome == "success" for r in self._records), sum(r.attempted for r in self._records),
            len(self._records) if self._store else None, usage_tracker(self._records),
            self._error, self._pending)

    def _preflight(self, base, turn):
        # 预留有界失败回执。只计算候选编码长度，不生成磁盘占位记录。
        large = 2**63 - 1
        audit = ToolAudit(call_id="a"*32, name="document_lookup", end="denied",
                          elapsed_ms=large, error="tool_denied") if turn.mock_call else None
        reserve = TurnRecord(**base, outcome="response_too_large", attempted=True, usage=TokenUsage(*([large]*4)),
                             audit=audit, input_bytes=large)
        # 有合法查询参数时，最小成功记录也必须包含投影及审计的编码空间。
        extra = {}
        if turn.mock_call and turn.mock_call.name == "document_lookup":
            try:
                args = Lookup.model_validate(dict(turn.mock_call.arguments))
            except ValidationError:
                pass
            else:
                extra["audit"] = ToolAudit(call_id=audit.call_id, name=audit.name,
                                           end="success", elapsed_ms=0)
                extra["mock_projection"] = MockReceipt(
                    call_id=audit.call_id, name=audit.name, document_id=args.document_id,
                    source="mock", title_present=True, title_length=1)
        minimal = TurnRecord(**base, outcome="success", attempted=True, usage=TokenUsage(0, 0, 0, 0),
                             user_text=turn.text, assistant_text="x", **extra)
        if not self._store.fits(self._lease, reserve) or not self._store.fits(self._lease, minimal):
            raise CoreError("history_full")

    async def run_turn(self, turn: TurnInput):
        self._check_loop()
        if self._state != "idle":
            raise CoreError(self._state)
        if not isinstance(turn, TurnInput) or (turn.turn_id and self.scope.role != "main"):
            raise CoreError("invalid_input")
        if turn.mock_call and not self._mock_enabled:
            raise CoreError("tool_denied")
        key = turn.context.request_id
        if key in self._index:
            row = self._index[key]
            return TurnResult(self.scope.conversation_id, self.instance_id, row.sequence, key,
                              row.outcome, row.sequence if self._store else None)
        if self._accepted >= self._limit:
            raise CoreError("turn_limit")
        config = self._provider.config
        base = dict(sequence=len(self._records)+1, request_id=key, turn_id=turn.turn_id,
                    source=self.scope.source, timestamp_ms=time_ns()//1_000_000, model=config.model, profile_id=config.profile_id,
                    template_version=self.scope.template_version)
        if self._store:
            self._preflight(base, turn)
        self._active = asyncio.current_task()
        self._cancel_count = self._active.cancelling()
        self._exit.clear()
        self._state = "busy"
        self._accepted += 1
        self._error = None
        try:
            return await self._execute(turn, base)
        finally:
            self._active = None
            if self._state == "busy":
                self._state = "idle"
            self._exit.set()

    async def _execute(self, turn, base):
        audit = receipt = response = view = error = None
        attempted = False
        usage = TokenUsage()
        try:
            system = self._template.render(turn.template_vars)
            if turn.mock_call:
                receipt, audit = lookup(self._tools, self._permission, self.scope, turn.mock_call)
                if not receipt:
                    raise CoreError(audit.error)
            current = Message("user", turn.text + (receipt.projection if receipt else ""))
            view = build_context(self.scope, self._records, system, current, self._policy)
            request = LLMRequest(view.messages, turn.max_output_tokens, turn.output)
            attempted = True
            response = await self._provider.complete(request, turn.context)
            usage = response.usage
            if (response.source != self.scope.source or response.request_id != base["request_id"]
                    or response.profile_id != base["profile_id"]):
                raise CoreError("invalid_response")
            if response.finish_reason != "stop":
                raise CoreError("truncated")
        except asyncio.CancelledError:
            error = asyncio.CancelledError()
        except LLMError as exc:
            error, usage = exc, exc.usage
        except CoreError as exc:
            error = exc
        except Exception:
            error = CoreError("turn_failed")

        if self._closing or self._active.cancelling() > self._cancel_count:
            error = asyncio.CancelledError()
        cancelled = isinstance(error, asyncio.CancelledError)
        outcome = "cancelled" if cancelled else error.code if error else "success"
        # 开始提交后仅核对这一条最终记录，不能再补写取消或失败记录。
        self._pending = usage if attempted else None
        try:
            meta = dict(**base, attempted=attempted, usage=usage, audit=audit,
                        input_bytes=view.stats.used_bytes if view else 0)
            content = {} if error else dict(user_text=turn.text, assistant_text=response.text,
                                            mock_projection=receipt)
            row = TurnRecord(**meta, outcome=outcome, **content,
                             omitted_sequences=view.stats.omitted_sequences if view else ())
            if self._store:
                if not self._store.fits(self._lease, row):
                    if not error:
                        error = CoreError("history_full")
                        outcome = error.code
                    row = TurnRecord(**meta, outcome=outcome)
                revision, interrupted = await _disk(self._store.append_turn, self._lease,
                                                     len(self._records), row)
                cancelled |= interrupted
                self._records = self._lease.records
            else:
                revision = None
                self._records += (row,)
            self._index[row.request_id] = row
            self._pending = None
        except (Exception, asyncio.CancelledError) as exc:
            self._state = "faulted"
            self._error = exc.code if isinstance(exc, CoreError) else "storage_error"
            if cancelled or isinstance(exc, asyncio.CancelledError):
                raise asyncio.CancelledError from None
            raise CoreError(self._error, outcome) from None

        self._error = outcome if error else None
        if cancelled or self._closing:
            raise asyncio.CancelledError
        if error:
            raise error
        return TurnResult(self.scope.conversation_id, self.instance_id, row.sequence, row.request_id,
                          outcome, revision, response, receipt, view.stats)

    async def aclose(self):
        self._check_loop()
        if self._active is asyncio.current_task():
            raise CoreError("self_close")
        if self._closing is None:
            self._state = "closing"
            self._closing = self._loop.create_task(self._close())
            self._closing.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        await asyncio.shield(self._closing)

    async def _close(self):
        await self._exit.wait()
        if self._lease:
            try:
                await _disk(self._store.release, self._lease)
            except CoreError:
                self._state = "faulted"
                raise
        self._state = "closed"
        self._final = self.snapshot()
        self._lease = self._template = self._tools = self._provider = None
        self._records = ()
        self._index.clear()

    async def __aenter__(self):
        self._check_loop()
        if self._state != "idle":
            raise CoreError(self._state)
        return self

    async def __aexit__(self, *_):
        await self.aclose()
