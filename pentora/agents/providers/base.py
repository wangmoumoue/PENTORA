"""Provider interfaces for a later LLM-backed Planner/Worker."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class LLMResponse:
    content: str
    tool_calls: list[dict]


class LLMProvider(Protocol):
    def complete(self, system_prompt: str, user_prompt: str, tools: list[dict] | None = None) -> LLMResponse:
        ...
