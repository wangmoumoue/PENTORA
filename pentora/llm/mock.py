"""显式注入的本地剧本，无 SDK、环境配置或网络回退。"""

import asyncio
from dataclasses import dataclass, field
from types import MappingProxyType

from .models import LLMError, LLMRequest, TokenUsage
from .provider import _Provider, _Reply


@dataclass(frozen=True, slots=True)
class MockScript:
    expected: LLMRequest
    text: str = field(default="", repr=False)
    reason: str = "stop"
    usage: TokenUsage = TokenUsage()
    error: str | None = None
    entered: asyncio.Event | None = None
    release: asyncio.Event | None = None
    cancel_seen: asyncio.Event | None = None
    cleanup_release: asyncio.Event | None = None
    exited: asyncio.Event | None = None

    def __post_init__(self):
        if (not isinstance(self.expected, LLMRequest) or not isinstance(self.usage, TokenUsage)
                or self.error not in (None, "transport", "rate_limited", "refused", "timeout")):
            raise LLMError("invalid_script", "config")


class MockLLMProvider(_Provider):
    source = "mock"

    def __init__(self, config, scripts):
        super().__init__(config)
        self._scripts = MappingProxyType(dict(scripts))
        if not all(isinstance(v, MockScript) for v in self._scripts.values()):
            raise LLMError("invalid_script", "config")

    async def _send(self, key, request, schema):
        script = self._scripts.get(key)
        if script is None or request != script.expected:
            raise LLMError("script_mismatch", "request", key)
        if script.entered:
            script.entered.set()
        try:
            if script.release:
                await script.release.wait()
            if script.error:
                raise LLMError(script.error, "request", key, script.usage)
            return _Reply(script.text, script.reason, script.usage, self.config.model)
        except asyncio.CancelledError:
            if script.cancel_seen:
                script.cancel_seen.set()
            if script.cleanup_release:
                await script.cleanup_release.wait()
            raise
        finally:
            if script.exited:
                script.exited.set()
