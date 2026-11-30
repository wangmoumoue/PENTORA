"""Worker: claim one Intent, execute a tool and write the result back."""

import logging
import os
import threading

from ...tools.executor import (
    ToolError,
    ToolExecutionFailed,
    ToolExecutor,
    ToolPolicyDenied,
    ToolScopeDenied,
)
from ..context import load_task_context
from ..contracts import WorkerResult
from ..store import AgentStore
from .rules import RuleBasedWorkerStrategy

logger = logging.getLogger(__name__)


def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class Worker:
    def __init__(self, database, strategy=None, executor=None, claim_ttl_seconds=None, retries=0):
        self.database = database
        self.store = AgentStore(database)
        self.strategy = strategy or RuleBasedWorkerStrategy()
        self.executor = executor or ToolExecutor(database)
        self.claim_ttl_seconds = claim_ttl_seconds or _env_int("PENTORA_INTENT_TTL_SECONDS", 300, 30)
        self.retries = max(0, retries)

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

    def run_once(self, task_id, owner="worker-1", intent_id=None, retries=None):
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
            return self._execute(task_id, context, intent, token, owner, retries)
        finally:
            stop.set()

    def _execute(self, task_id, context, intent, token, owner, retries):
        call = self.strategy.choose(context, intent)
        if call is None:
            self._settle(context, intent["id"], token, "blocked", "no executable tool for intent")
            return WorkerResult(
                task_id=task_id, intent_id=intent["id"], state="blocked",
                error="no executable tool for intent",
            )
        attempts = 1 + (self.retries if retries is None else max(0, retries))
        last_error = None
        for attempt in range(attempts):
            try:
                result = self.executor.run(
                    task_id,
                    call.tool_key,
                    call.arguments,
                    node_id=intent["id"],
                    intent_id=intent["id"],
                    complete_intent=False,
                    actor=owner,
                    require_running=True,
                )
            except ToolPolicyDenied as exc:
                if exc.status_code == 409:
                    self.store.release_intent(context, intent["id"], token, str(exc))
                    return WorkerResult(
                        task_id=task_id, intent_id=intent["id"], state="released",
                        tool_key=call.tool_key, usage_id=exc.usage_id, error=str(exc),
                    )
                self._settle(context, intent["id"], token, "blocked", str(exc)[:1000])
                return WorkerResult(
                    task_id=task_id, intent_id=intent["id"], state="blocked",
                    tool_key=call.tool_key, usage_id=exc.usage_id, error=str(exc),
                )
            except ToolScopeDenied as exc:
                self._settle(context, intent["id"], token, "blocked", "target is outside the task scope")
                return WorkerResult(
                    task_id=task_id, intent_id=intent["id"], state="blocked",
                    tool_key=call.tool_key, usage_id=exc.usage_id,
                    error="target is outside the task scope",
                )
            except ToolExecutionFailed as exc:
                last_error = str(exc)
                if attempt + 1 < attempts:
                    logger.warning(
                        "worker retrying intent",
                        extra={"task_id": task_id, "intent_id": intent["id"], "attempt": attempt + 1},
                    )
                    continue
                self._settle(context, intent["id"], token, "blocked", last_error[:1000])
                return WorkerResult(
                    task_id=task_id, intent_id=intent["id"], state="blocked",
                    tool_key=call.tool_key, error=last_error,
                )
            except ToolError as exc:
                self._settle(context, intent["id"], token, "blocked", str(exc)[:1000])
                return WorkerResult(
                    task_id=task_id, intent_id=intent["id"], state="blocked",
                    tool_key=call.tool_key, error=str(exc),
                )
            except Exception:
                logger.exception(
                    "worker execution failed",
                    extra={"task_id": task_id, "intent_id": intent["id"]},
                )
                self._settle(context, intent["id"], token, "blocked", "tool execution failed")
                return WorkerResult(
                    task_id=task_id, intent_id=intent["id"], state="blocked",
                    tool_key=call.tool_key, error="tool execution failed",
                )
            ingest = result.get("ingest") or {}
            fact_node_id = ingest.get("fact_node_id")
            self._settle(context, intent["id"], token, "done")
            logger.info(
                "worker completed intent",
                extra={
                    "task_id": task_id, "intent_id": intent["id"],
                    "tool_key": call.tool_key, "usage_id": result.get("usage_id"),
                },
            )
            return WorkerResult(
                task_id=task_id, intent_id=intent["id"], state="done",
                tool_key=call.tool_key, usage_id=result.get("usage_id"),
                fact_node_id=fact_node_id,
            )
        self._settle(context, intent["id"], token, "blocked", last_error or "tool execution failed")
        return WorkerResult(
            task_id=task_id, intent_id=intent["id"], state="blocked",
            tool_key=call.tool_key, error=last_error or "tool execution failed",
        )
