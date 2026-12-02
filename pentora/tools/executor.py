"""Reusable, policy-gated tool execution entry point."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from ..governance.access import evaluate_targets, load_scope_rules
from ..governance.policy import (
    ToolConcurrencyLimited,
    ToolPolicy,
    ToolPolicyError,
    ToolRateLimited,
    ToolTaskNotRunning,
)
from .base import ToolExecutionError
from .pipeline import ingest_collection
from .process import OfflineProcessError
from .registry import TOOLS
from .runtime import ToolRuntime, tool_runtime

logger = logging.getLogger(__name__)


class ToolError(Exception):
    status_code = 400


class ToolNotFound(ToolError):
    status_code = 404

    def __init__(self, tool_key):
        super().__init__(f"tool not found: {tool_key}")


class ToolDisabled(ToolError):
    status_code = 403

    def __init__(self, tool_key):
        super().__init__(f"tool is disabled: {tool_key}")


class ToolArgumentsInvalid(ToolError):
    status_code = 422


class ToolNodeInvalid(ToolError):
    status_code = 404


class ToolIntentInvalid(ToolError):
    status_code = 422


class ToolScopeDenied(ToolError):
    status_code = 403

    def __init__(self, usage_id, decisions):
        super().__init__("target is outside the task scope")
        self.usage_id = usage_id
        self.decisions = decisions


class ToolPolicyDenied(ToolError):
    def __init__(self, reason, status_code=403, usage_id=None):
        super().__init__(reason)
        self.status_code = status_code
        self.usage_id = usage_id


class ToolExecutionFailed(ToolError):
    def __init__(self, message, status_code=502):
        super().__init__(message)
        self.status_code = status_code


class ToolExecutionTimeout(ToolExecutionFailed):
    pass


def _utc_now():
    return datetime.now(timezone.utc)


class ToolExecutor:
    """Validate, policy-check, execute and persist one tool call."""

    def __init__(self, database, policy=None):
        self.database = database
        self.policy = policy or ToolPolicy.from_env()

    def task_context(self, conn, task_id):
        row = conn.execute(
            """
            SELECT t.id AS task_id, t.company_id, t.status AS task_status,
                e.id AS exploration_id
            FROM tasks t JOIN explorations e ON t.exploration_id = e.id
            WHERE t.id = %s
            """, (task_id,),
        ).fetchone()
        if row is None:
            raise ToolNodeInvalid(f"task exploration not found: {task_id}")
        return row

    def validate_nodes(self, conn, exploration_id, node_id, intent_id):
        if node_id is not None:
            row = conn.execute(
                "SELECT kind FROM exploration_nodes WHERE exploration_id = %s AND id = %s",
                (exploration_id, node_id),
            ).fetchone()
            if row is None:
                raise ToolNodeInvalid("node not found in this task")
        if intent_id is not None:
            row = conn.execute(
                "SELECT kind FROM exploration_nodes WHERE exploration_id = %s AND id = %s",
                (exploration_id, intent_id),
            ).fetchone()
            if row is None or row["kind"] != "intent":
                raise ToolIntentInvalid("intent_id must refer to an intent in this task")

    @staticmethod
    def insert_usage(conn, *, tool_key, task_id, exploration_id, node_id, intent_id, status,
                     result, error, duration_ms, started_at, finished_at, agent_key=None):
        return conn.execute(
            """
            INSERT INTO tool_usage (
                tool_key, agent_key, task_id, exploration_id, node_id, intent_id, status,
                result, error, duration_ms, started_at, finished_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                tool_key, agent_key, task_id, exploration_id, node_id, intent_id, status,
                Jsonb(result) if result is not None else None,
                error, duration_ms, started_at, finished_at,
            ),
        ).fetchone()

    @staticmethod
    def finish_usage(conn, usage_id, status, *, result=None, error=None, duration_ms=0):
        return conn.execute(
            """
            UPDATE tool_usage SET status = %s, result = %s, error = %s,
                duration_ms = %s, finished_at = now()
            WHERE id = %s AND status = 'running'
            RETURNING *
            """, (
                status,
                Jsonb(result) if result is not None else None,
                (error or "").replace("\x00", "")[:4000] if error else None,
                duration_ms, usage_id,
            ),
        ).fetchone()

    def record_failure(self, usage_id, error, duration_ms, status="error", actor=None):
        try:
            with self.database.connect() as conn:
                self.finish_usage(
                    conn, usage_id, status, error=error, duration_ms=duration_ms,
                )
        except Exception:
            logger.exception("failed to record tool error", extra={"usage_id": usage_id})

    def _run_with_timeout(self, adapter, parsed, runtime=None):
        def execute():
            if runtime is None:
                return adapter.run(parsed)
            with tool_runtime(runtime):
                return adapter.run(parsed)

        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(execute)
        try:
            return future.result(timeout=self.policy.max_tool_seconds)
        except FutureTimeout as exc:
            pool.shutdown(wait=False, cancel_futures=True)
            raise ToolExecutionTimeout(
                f"tool exceeded {self.policy.max_tool_seconds}s", 504,
            ) from exc
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def run(self, task_id, tool_key, arguments, *, node_id=None, intent_id=None,
            complete_intent=False, actor="api", require_running=False):
        adapter = TOOLS.get(tool_key)
        if adapter is None:
            raise ToolNotFound(tool_key)
        try:
            parsed = adapter.input_model.model_validate(arguments)
            targets = adapter.targets(parsed) if adapter.targets is not None else []
        except ValidationError as exc:
            raise ToolArgumentsInvalid("arguments do not match the tool input schema") from exc
        except (ToolExecutionError, ValueError) as exc:
            raise ToolArgumentsInvalid(str(exc)) from exc

        denied = None
        policy_error = None
        usage = None
        with self.database.connect() as conn:
            context = self.task_context(conn, task_id)
            self.validate_nodes(conn, context["exploration_id"], node_id, intent_id)
            catalog = conn.execute(
                "SELECT enabled FROM tools WHERE key = %s FOR SHARE", (tool_key,),
            ).fetchone()
            if catalog is None or not catalog["enabled"]:
                raise ToolDisabled(tool_key)
            try:
                self.policy.check_tool(tool_key)
                self.policy.check_lab_environment(conn, task_id, tool_key)
                if (require_running or self.policy.require_running) and context["task_status"] != "running":
                    raise ToolTaskNotRunning(
                        f"task is {context['task_status']}; tool execution requires running",
                    )
                self.policy.check_target_gate(conn, task_id, intent_id)
                decisions = evaluate_targets(load_scope_rules(conn, task_id), targets)
                rejected = [decision for decision in decisions if not decision["allowed"]]
                if rejected:
                    started_at = _utc_now()
                    usage = self.insert_usage(
                        conn,
                        tool_key=tool_key,
                        task_id=task_id,
                        exploration_id=context["exploration_id"],
                        node_id=node_id,
                        intent_id=intent_id,
                        status="rejected",
                        result=None,
                        error="target is outside the task scope",
                        duration_ms=0,
                        started_at=started_at,
                        finished_at=started_at,
                        agent_key=actor,
                    )
                    denied = (usage["id"], decisions)
                else:
                    self.policy.acquire_slot(conn, task_id)
                    started_at = _utc_now()
                    usage = self.insert_usage(
                        conn,
                        tool_key=tool_key,
                        task_id=task_id,
                        exploration_id=context["exploration_id"],
                        node_id=node_id,
                        intent_id=intent_id,
                        status="running",
                        result=None,
                        error=None,
                        duration_ms=0,
                        started_at=started_at,
                        finished_at=None,
                        agent_key=actor,
                    )
            except ToolPolicyError as exc:
                status = "rate_limited" if isinstance(
                    exc, (ToolRateLimited, ToolConcurrencyLimited),
                ) else "blocked"
                started_at = _utc_now()
                usage = self.insert_usage(
                    conn,
                    tool_key=tool_key,
                    task_id=task_id,
                    exploration_id=context["exploration_id"],
                    node_id=node_id,
                    intent_id=intent_id,
                    status=status,
                    result=None,
                    error=str(exc),
                    duration_ms=0,
                    started_at=started_at,
                    finished_at=started_at,
                    agent_key=actor,
                )
                policy_error = (exc, usage["id"], status)
        if policy_error is not None:
            exc, usage_id, status = policy_error
            logger.warning(
                "tool blocked by policy",
                extra={"task_id": task_id, "tool_key": tool_key, "usage_id": usage_id, "status": status},
            )
            raise ToolPolicyDenied(str(exc), exc.status_code, usage_id) from exc
        if denied is not None:
            logger.warning(
                "tool rejected by scope",
                extra={"task_id": task_id, "tool_key": tool_key, "actor": actor},
            )
            raise ToolScopeDenied(*denied)

        started = time.perf_counter()
        try:
            runtime = ToolRuntime(
                self.database, task_id, context["exploration_id"],
                context["company_id"], actor, intent_id,
            )
            raw = self._run_with_timeout(adapter, parsed, runtime)
            output = adapter.output_model.model_validate(raw).model_dump(mode="json")
        except ToolExecutionTimeout as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            self.record_failure(usage["id"], str(exc), duration_ms, status="timeout", actor=actor)
            raise
        except OfflineProcessError as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            self.record_failure(usage["id"], str(exc), duration_ms, actor=actor)
            raise ToolExecutionFailed(str(exc), 503) from exc
        except ToolExecutionError as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            self.record_failure(usage["id"], str(exc), duration_ms, actor=actor)
            raise ToolExecutionFailed(str(exc), 502) from exc
        except ValidationError as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            self.record_failure(
                usage["id"], "tool output did not match its schema", duration_ms, actor=actor,
            )
            raise ToolExecutionFailed("tool output did not match its schema", 502) from exc
        except Exception as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            logger.exception("tool execution failed", extra={"task_id": task_id, "tool_key": tool_key})
            self.record_failure(usage["id"], "tool execution failed", duration_ms, actor=actor)
            raise ToolExecutionFailed("tool execution failed", 500) from exc
        duration_ms = int((time.perf_counter() - started) * 1000)

        stopped = False
        lease_expired = False
        ingest = None
        enforce_running = require_running or self.policy.require_running
        with self.database.connect() as conn:
            task_state = conn.execute(
                "SELECT status FROM tasks WHERE id = %s", (task_id,),
            ).fetchone()
            if enforce_running and (task_state is None or task_state["status"] != "running"):
                self.finish_usage(
                    conn, usage["id"], "blocked",
                    error="task is no longer running", duration_ms=duration_ms,
                )
                stopped = True
            else:
                finished = self.finish_usage(
                    conn, usage["id"], "success", result=output, duration_ms=duration_ms,
                )
                if finished is None:
                    lease_expired = True
                else:
                    if adapter.category in ("collection", "security"):
                        ingest = ingest_collection(
                            conn,
                            task_id=task_id,
                            task_company_id=context["company_id"],
                            exploration_id=context["exploration_id"],
                            tool_key=tool_key,
                            usage_id=usage["id"],
                            result=output,
                            intent_id=intent_id,
                        )
                    if complete_intent and intent_id is not None:
                        conn.execute(
                            """
                            UPDATE exploration_nodes SET state = 'done',
                                completed_at = COALESCE(completed_at, now())
                            WHERE exploration_id = %s AND id = %s AND kind = 'intent'
                            """, (context["exploration_id"], intent_id),
                        )
                    conn.execute(
                        """
                        INSERT INTO activity (
                            exploration_id, node_id, kind, summary, tool, tool_use_id, metadata
                        ) VALUES (%s, %s, 'tool_run', %s, %s, %s, %s)
                        """,
                        (
                            context["exploration_id"], node_id or intent_id,
                            f"Ran tool {tool_key}", tool_key, str(usage["id"]),
                            Jsonb({
                                "tool_usage_id": usage["id"], "status": "success",
                                "actor": actor, "duration_ms": duration_ms,
                            }),
                        ),
                    )
        if stopped:
            raise ToolPolicyDenied("task is no longer running", 409, usage["id"])
        if lease_expired:
            raise ToolExecutionFailed("tool execution lease expired", 504)
        logger.info(
            "tool run",
            extra={
                "task_id": task_id, "tool_key": tool_key, "usage_id": usage["id"],
                "status": "success", "actor": actor, "duration_ms": duration_ms,
            },
        )
        return {
            "tool_key": tool_key,
            "usage_id": usage["id"],
            "status": "success",
            "duration_ms": duration_ms,
            "result": output,
            "ingest": ingest,
        }
