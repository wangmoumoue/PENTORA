"""Ordered LLM provider pool with failover."""

from .base import LLMResponse


class LLMPool:
    def __init__(self, providers):
        self.providers = [provider for provider in providers if provider is not None]

    @property
    def model(self):
        return ",".join(getattr(provider, "model", "unknown") for provider in self.providers)

    def complete(self, system_prompt, user_prompt, tools=None):
        if not self.providers:
            raise RuntimeError("no LLM providers configured")
        last_error = None
        for provider in self.providers:
            try:
                return provider.complete(system_prompt, user_prompt, tools)
            except Exception as exc:
                last_error = exc
                continue
        raise last_error or RuntimeError("all LLM providers failed")

    def __bool__(self):
        return bool(self.providers)
