"""Multi-turn WorkerAgent: model -> tools -> observations -> model."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from ...tools.executor import (
    ToolError,
    ToolExecutionFailed,
    ToolPolicyDenied,
    ToolScopeDenied,
)
from ...tools.registry import TOOLS
from ..context import load_task_context
from ..llm_context import llm_call
from .prompts import WORKER_AGENT_SYSTEM_PROMPT, build_worker_agent_prompt
from .tools import build_tool_schemas

logger = logging.getLogger(__name__)

MAX_OBSERVATION_CHARS = 12000


@dataclass(frozen=True)
class ToolCallSpec:
    call_id: str
    name: str
    arguments: dict
    raw: dict = field(default_factory=dict)


@dataclass
class AgentOutcome:
    state: str
    summary: str = ""
    usage_ids: tuple[int, ...] = ()
    fact_node_ids: tuple[int, ...] = ()
    finding_ids: tuple[int, ...] = ()
    asset_ids: tuple[int, ...] = ()
    tool_calls: int = 0
    tool_keys: tuple[str, ...] = ()
    turns: int = 0
    error: str = ""


class _Blocked(Exception):
    def __init__(self, error):
        super().__init__(error)
        self.error = error


class WorkerAgent:
    """Run one Intent as a bounded multi-turn tool-using agent."""

    def __init__(
        self,
        database,
        provider,
        executor,
        *,
        task_id,
        context,
        intent,
        owner,
        max_turns=8,
        max_seconds=120,
    ):
        self.database = database
        self.provider = provider
        self.executor = executor
        self.task_id = task_id
        self.context = context
        self.intent = intent
        self.owner = owner
        self.max_turns = max_turns
        self.max_seconds = max_seconds
        self._usage_ids = []
        self._fact_node_ids = []
        self._finding_ids = []
        self._asset_ids = []
        self._tool_keys = []
        self._tool_calls = 0

    def run(self):
        messages = [
            {"role": "system", "content": WORKER_AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": build_worker_agent_prompt(self.context, self.intent)},
        ]
        tools = build_tool_schemas()
        started = time.monotonic()

        try:
            for turn in range(1, self.max_turns + 1):
                if not self._task_running():
                    return self._outcome("stopped", "task is no longer running", turns=turn - 1)
                if time.monotonic() - started > self.max_seconds:
                    return self._outcome(
                        "exhausted", "worker time budget exhausted", turns=turn - 1,
                    )

                response = self._chat(messages, tools)
                if not self._task_running():
                    return self._outcome("stopped", "task is no longer running", turns=turn)
                calls = self._normalize_calls(response.tool_calls)
                if not calls:
                    summary = (response.content or "").strip()
                    return self._outcome(
                        "done", summary or "worker finished", turns=turn,
                    )

                messages.append({
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": [call.raw for call in calls],
                })
                for call in calls:
                    if not self._task_running():
                        return self._outcome("stopped", "task is no longer running", turns=turn)
                    observation = self._execute_call(call)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.call_id,
                        "content": self._observation_text(observation),
                    })
        except _Blocked as exc:
            return self._outcome("blocked", "", error=exc.error)
        except Exception as exc:
            logger.exception(
                "worker agent failed",
                extra={"task_id": self.task_id, "intent_id": self.intent.get("id")},
            )
            return self._outcome("blocked", "", error=str(exc)[:1000])

        return self._outcome(
            "exhausted", "worker reached max turns", turns=self.max_turns,
        )

    def _chat(self, messages, tools):
        if hasattr(self.provider, "chat"):
            with llm_call(self.task_id, "worker_agent"):
                return self.provider.chat(messages, tools)
        # Providers without chat still get one completion, but cannot carry a
        # tool-observation loop; the caller normally falls back to one-shot.
        system = messages[0]["content"]
        user = messages[-1]["content"]
        with llm_call(self.task_id, "worker_agent"):
            return self.provider.complete(system, user, tools)

    def _task_running(self):
        try:
            return load_task_context(self.database, self.task_id).status == "running"
        except Exception:
            return False

    def _normalize_calls(self, raw_calls):
        calls = []
        for index, raw in enumerate(raw_calls or ()):
            if not isinstance(raw, dict):
                continue
            function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
            name = function.get("name") or raw.get("tool_key")
            arguments = function.get("arguments", raw.get("arguments", {}))
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            calls.append(ToolCallSpec(
                call_id=str(raw.get("id") or f"call_{index}"),
                name=name if isinstance(name, str) else "",
                arguments=arguments if isinstance(arguments, dict) else {},
                raw=raw,
            ))
        return calls

    def _execute_call(self, call):
        if call.name not in TOOLS:
            return {"tool": call.name, "error": "unknown tool"}
        try:
            result = self.executor.run(
                self.task_id,
                call.name,
                call.arguments,
                node_id=self.intent["id"],
                intent_id=self.intent["id"],
                complete_intent=False,
                actor=self.owner,
                require_running=True,
            )
        except (ToolScopeDenied, ToolPolicyDenied) as exc:
            raise _Blocked(str(exc)) from exc
        except (ToolExecutionFailed, ToolError) as exc:
            return {"tool": call.name, "error": str(exc)[:2000]}
        except Exception as exc:
            logger.exception(
                "worker agent tool failed",
                extra={"task_id": self.task_id, "tool": call.name},
            )
            return {"tool": call.name, "error": str(exc)[:2000]}

        self._tool_calls += 1
        if call.name not in self._tool_keys:
            self._tool_keys.append(call.name)
        usage_id = result.get("usage_id")
        if isinstance(usage_id, int):
            self._append_unique(self._usage_ids, usage_id)
        ingest = result.get("ingest") or {}
        fact_id = ingest.get("fact_node_id")
        if isinstance(fact_id, int):
            self._append_unique(self._fact_node_ids, fact_id)
        for finding_id in ingest.get("finding_ids") or ():
            if isinstance(finding_id, int):
                self._append_unique(self._finding_ids, finding_id)
        for asset_id in ingest.get("asset_ids") or ():
            if isinstance(asset_id, int):
                self._append_unique(self._asset_ids, asset_id)

        return {
            "tool": call.name,
            "status": "success",
            "usage_id": usage_id,
            "result": result.get("result"),
        }

    @staticmethod
    def _append_unique(values, value):
        if value not in values:
            values.append(value)

    @staticmethod
    def _observation_text(observation):
        text = json.dumps(observation, ensure_ascii=False, default=str)
        if len(text) > MAX_OBSERVATION_CHARS:
            return text[:MAX_OBSERVATION_CHARS] + "...[truncated]"
        return text

    def _outcome(self, state, summary="", *, error="", turns=0):
        return AgentOutcome(
            state=state,
            summary=summary,
            usage_ids=tuple(self._usage_ids),
            fact_node_ids=tuple(self._fact_node_ids),
            finding_ids=tuple(self._finding_ids),
            asset_ids=tuple(self._asset_ids),
            tool_calls=self._tool_calls,
            tool_keys=tuple(self._tool_keys),
            turns=turns,
            error=error,
        )
