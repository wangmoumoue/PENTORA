"""LLM-backed Planner strategy with deterministic fallback."""

import logging

from ...tools.registry import TOOLS
from ..contracts import IntentDraft
from ..llm_context import llm_call
from ..llm_utils import extract_json
from .prompts import PLANNER_SYSTEM_PROMPT, build_planner_prompt
from .rules import RuleBasedPlannerStrategy

logger = logging.getLogger(__name__)


class LLMPlannerStrategy:
    def __init__(self, provider, fallback=None, max_intents=5):
        self.provider = provider
        self.fallback = fallback or RuleBasedPlannerStrategy(max_intents=max_intents)
        self.max_intents = max_intents

    def _parse(self, context, content):
        data = extract_json(content)
        raw = data.get("intents")
        if not isinstance(raw, list):
            raise ValueError("LLM planner reply has no intents array")
        asset_ids = {asset["id"] for asset in context.assets}
        goal_id = context.open_goal["id"] if context.open_goal else None
        drafts = []
        for item in raw[:self.max_intents]:
            if not isinstance(item, dict):
                continue
            summary = str(item.get("summary") or "").strip()
            tool_key = item.get("tool_key")
            arguments = item.get("arguments")
            if not summary or tool_key not in TOOLS or not isinstance(arguments, dict):
                continue
            try:
                adapter = TOOLS[tool_key]
                adapter.input_model.model_validate(arguments)
            except Exception:
                continue
            anchors = []
            for asset_id in item.get("anchor_asset_ids") or []:
                if isinstance(asset_id, int) and asset_id in asset_ids:
                    anchors.append(asset_id)
            try:
                priority = int(item.get("priority", 0))
            except (TypeError, ValueError):
                priority = 0
            intent_ids = {node["id"] for node in context.intents}
            depends_on = []
            for dependency in item.get("depends_on") or []:
                if isinstance(dependency, int) and dependency in intent_ids:
                    depends_on.append(dependency)
            drafts.append(IntentDraft(
                summary=summary[:200],
                detail=str(item.get("detail") or "")[:4000],
                tool_key=tool_key,
                arguments=arguments,
                priority=max(-2**31, min(2**31 - 1, priority)),
                anchor_asset_ids=tuple(anchors),
                goal_node_id=goal_id,
                depends_on=tuple(depends_on),
            ))
        return drafts

    def plan(self, context):
        if self.provider is None:
            return self.fallback.plan(context)
        try:
            with llm_call(context.task_id, "planner"):
                response = self.provider.complete(
                    PLANNER_SYSTEM_PROMPT, build_planner_prompt(context),
                )
            return self._parse(context, response.content)
        except Exception:
            logger.exception("LLM planner failed; using deterministic fallback", extra={"task_id": context.task_id})
            return self.fallback.plan(context)
