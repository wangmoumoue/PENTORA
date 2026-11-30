"""LLM-backed Worker strategy with deterministic fallback."""

import logging

from ...tools.registry import TOOLS
from ..contracts import ToolCall
from ..llm_context import llm_call
from ..llm_utils import extract_json
from .prompts import WORKER_SYSTEM_PROMPT, build_worker_prompt
from .rules import RuleBasedWorkerStrategy

logger = logging.getLogger(__name__)


class LLMWorkerStrategy:
    def __init__(self, provider, fallback=None):
        self.provider = provider
        self.fallback = fallback or RuleBasedWorkerStrategy()

    def choose(self, context, intent):
        if self.provider is None:
            return self.fallback.choose(context, intent)
        try:
            with llm_call(context.task_id, "worker"):
                response = self.provider.complete(
                    WORKER_SYSTEM_PROMPT, build_worker_prompt(context, intent),
                )
            data = extract_json(response.content)
            if data.get("blocked_reason"):
                return None
            tool_key = data.get("tool_key")
            arguments = data.get("arguments")
            if tool_key not in TOOLS or not isinstance(arguments, dict):
                raise ValueError("LLM worker returned an unknown tool or invalid arguments")
            TOOLS[tool_key].input_model.model_validate(arguments)
            return ToolCall(tool_key, arguments)
        except Exception:
            logger.exception("LLM worker failed; using deterministic fallback", extra={"task_id": context.task_id})
            return self.fallback.choose(context, intent)
