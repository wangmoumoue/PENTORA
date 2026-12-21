"""同一事件循环内共享许可和客户端，每次调用独立登记并回收。"""

import asyncio
from dataclasses import dataclass, field
from typing import Literal, Protocol

from .models import CallContext, LLMError, LLMRequest, LLMResponse, ProviderConfig, TokenUsage, validate_output


class LLMProvider(Protocol):
    @property
    def config(self) -> ProviderConfig: ...

    async def complete(self, request: LLMRequest, context: CallContext | None = None) -> LLMResponse: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _Reply:
    text: str | None = field(repr=False)
    reason: str
    usage: TokenUsage
    model: str


def _schema(output):
    if output is None:
        return None
    schema = output.model_json_schema()
    if schema.get("type") != "object":
        raise ValueError("object required")

    # 两种实现都要求对象关闭额外字段，所有键必填，可空值用联合类型表达。
    def check(node):
        if isinstance(node, list):
            for child in node:
                check(child)
        elif isinstance(node, dict):
            if node.get("type") == "object" and (
                    node.get("additionalProperties") is not False
                    or set(node.get("required", ())) != set(node.get("properties", {}))):
                raise ValueError("strict schema required")
            for child in node.values():
                check(child)

    check(schema)
    return schema


class _Provider:
    source: Literal["openai", "mock"]

    def __init__(self, config: ProviderConfig):
        if not isinstance(config, ProviderConfig):
            raise LLMError("invalid_config", "config")
        self._config = config
        self._loop = asyncio.get_running_loop()
        self._slots = asyncio.BoundedSemaphore(config.max_in_flight)
        self._calls: dict[str, asyncio.Task] = {}
        self._closing = None

    @property
    def config(self):
        return self._config

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise LLMError("wrong_loop", "lifecycle")

    async def __aenter__(self):
        self._check_loop()
        if self._closing:
            raise LLMError("closed", "lifecycle")
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    async def complete(self, request: LLMRequest, context: CallContext | None = None) -> LLMResponse:
        self._check_loop()
        start = self._loop.time()
        if context is None:
            context = CallContext()
        if not isinstance(context, CallContext) or not isinstance(request, LLMRequest):
            raise LLMError("invalid_request", "request")
        key = context.request_id
        if self._closing:
            raise LLMError("closed", "lifecycle", key)
        if key in self._calls:
            raise LLMError("duplicate_request", "request", key)
        if request.max_output_tokens and request.max_output_tokens > self.config.max_output_tokens:
            raise LLMError("invalid_request", "request", key)
        deadline = start + self.config.timeout_seconds
        if context.deadline is not None:
            deadline = min(deadline, context.deadline)
        child = self._loop.create_task(self._execute(key, request, start, deadline))
        self._calls[key] = child
        try:
            return await asyncio.shield(child)
        except asyncio.CancelledError:
            # 关闭与外部取消可能重叠，不重复打断已在进行的清理。
            if not child.cancelling() and not child.done():
                child.cancel()
            while not child.done():
                try:
                    await asyncio.shield(child)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not child.cancelled():
                child.exception()
            raise
        finally:
            del self._calls[key]

    async def _execute(self, key, request, start, deadline):
        stage = "admission"
        usage = TokenUsage()

        def check():
            if asyncio.current_task().cancelling() or self._closing:
                raise asyncio.CancelledError
            if self._loop.time() >= deadline:
                raise LLMError("timeout", stage, key, usage)

        check()
        operation = asyncio.current_task()
        expired = False

        def expire():
            nonlocal expired
            # 若关闭或调用方已经取消，截止时间不能再次打断异步清理。
            if not operation.cancelling() and not operation.done():
                expired = True
                operation.cancel()

        timer = self._loop.call_at(deadline, expire)
        try:
            async with self._slots:
                check()
                stage = "schema"
                schema = _schema(request.output)
                check()
                stage = "request"
                reply = await self._send(key, request, schema)
                usage = reply.usage
                check()
                stage = "response"
                if reply.reason in ("refusal", "content_filter"):
                    raise LLMError("refused", stage, key, usage)
                text = reply.text
                if reply.reason not in ("stop", "length") or not isinstance(text, str) or not text.strip():
                    raise LLMError("protocol", stage, key, usage)
                if len(text.encode()) > self.config.max_response_bytes:
                    raise LLMError("response_too_large", stage, key, usage)
                parsed = None
                if request.output:
                    stage = "validation"
                    if reply.reason != "stop":
                        raise LLMError("invalid_output", stage, key, usage)
                    parsed = validate_output(text, request.output)
                check()
                return LLMResponse(key, self.source, reply.model, self.config.profile_id, text, parsed,
                                   reply.reason, usage, int((self._loop.time() - start) * 1000))
        except asyncio.CancelledError:
            if not expired:
                raise
            code = "timeout"
        except LLMError:
            raise
        except Exception:
            code = {"schema": "invalid_schema", "validation": "invalid_output"}.get(stage, "protocol")
        finally:
            timer.cancel()
        # 离开异常处理块后再抛出，避免向上游附带包含敏感输入的异常链。
        raise LLMError("timeout" if expired else code, stage, key, usage)

    async def aclose(self):
        self._check_loop()
        if not self._closing:
            self._closing = self._loop.create_task(self._close())
        await asyncio.shield(self._closing)

    async def _close(self):
        pending = tuple(self._calls.values())
        for child in pending:
            if not child.cancelling() and not child.done():
                child.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self._release()
            return
        except Exception:
            pass
        raise LLMError("cleanup_failed", "close")

    async def _release(self):
        pass
