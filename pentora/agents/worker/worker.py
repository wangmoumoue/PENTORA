"""Worker: claim one Intent and run it as a multi-turn WorkerAgent."""

import logging
import os
import threading

from ...tools.executor import ToolExecutor
from ..context import load_task_context
from ..contracts import WorkerResult
from ..store import AgentStore
from .agent import WorkerAgent

logger = logging.getLogger(__name__)


def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class Worker:
    def __init__(self, database, executor=None, claim_ttl_seconds=None, retries=0, provider=None):
        self.database = database
        self.store = AgentStore(database)
        self.executor = executor or ToolExecutor(database)
        self.claim_ttl_seconds = claim_ttl_seconds or _env_int("PENTORA_INTENT_TTL_SECONDS", 300, 30)
        self.retries = max(0, retries)
        self.provider = provider

    def _settle(self, context, intent_id, token, state, reason=""):
        try:
            return self.store.settle_intent(context, intent_id, token, state, reason)
        except Exception:
            logger.exception(
                "failed to settle intent",
                extra={"task_id": context.task_id, "intent_id": intent_id, "state": state},
            )
            return None

    def _heartbeat_loop(self, intent_id, token, stop):
        while not stop.wait(max(5, self.claim_ttl_seconds // 3)):
            try:
                self.store.heartbeat_intent(intent_id, token)
            except Exception:
                logger.exception("intent heartbeat failed", extra={"intent_id": intent_id})

    def run_agent(self, task_id, owner="worker-1", intent_id=None, retries=None):
        """Claim one Intent and run the multi-turn WorkerAgent."""
        context = load_task_context(self.database, task_id)
        if context.status != "running":
            return WorkerResult(
                task_id=task_id, intent_id=intent_id, state=context.status,
                error="task is not running",
            )
        if intent_id is None:
            intent, token = self.store.claim_next_intent(context, owner)
        else:
            intent, token = self.store.claim_intent(context, intent_id, owner)
        if intent is None:
            return WorkerResult(
                task_id=task_id, intent_id=intent_id, state="idle",
                error="no claimable intent",
            )

        stop = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat_loop, args=(intent["id"], token, stop), daemon=True,
        )
        heartbeat.start()
        try:
            if self.provider is None or not hasattr(self.provider, "chat"):
                self._settle(
                    context, intent["id"], token, "blocked",
                    "WorkerAgent requires a chat-capable provider",
                )
                return WorkerResult(
                    task_id=task_id, intent_id=intent["id"], state="blocked",
                    error="WorkerAgent requires a chat-capable provider",
                )

            outcome = WorkerAgent(
                self.database,
                self.provider,
                self.executor,
                task_id=task_id,
                context=context,
                intent=intent,
                owner=owner,
                max_turns=_env_int("PENTORA_WORKER_MAX_TURNS", 8, 1),
                max_seconds=_env_int("PENTORA_WORKER_MAX_SECONDS", 120, 10),
            ).run()
            return self._settle_agent_outcome(context, intent, token, outcome)
        except Exception:
            logger.exception(
                "worker agent crashed",
                extra={"task_id": task_id, "intent_id": intent["id"]},
            )
            self._settle(context, intent["id"], token, "blocked", "worker agent crashed")
            return WorkerResult(
                task_id=task_id, intent_id=intent["id"], state="blocked",
                error="worker agent crashed",
            )
        finally:
            stop.set()

    def _settle_agent_outcome(self, context, intent, token, outcome):
        state = outcome.state
        if state not in ("done", "blocked", "exhausted", "stopped"):
            state = "blocked"
        reason = outcome.error or outcome.summary or state
        self._settle(context, intent["id"], token, state, reason[:1000])
        return WorkerResult(
            task_id=context.task_id,
            intent_id=intent["id"],
            state=state,
            tool_key=outcome.tool_keys[0] if outcome.tool_keys else None,
            usage_id=outcome.usage_ids[0] if outcome.usage_ids else None,
            usage_ids=outcome.usage_ids,
            fact_node_id=outcome.fact_node_ids[0] if outcome.fact_node_ids else None,
            fact_node_ids=outcome.fact_node_ids,
            finding_ids=outcome.finding_ids,
            asset_ids=outcome.asset_ids,
            tool_calls=outcome.tool_calls,
            summary=outcome.summary[:4000],
            error=outcome.error[:1000],
        )
