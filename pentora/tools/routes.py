"""HTTP API for offline utilities and scope-gated collection tools."""

import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from pydantic import StrictBool, ValidationError

from ..api import DB, Cursor, PageSize, ResourceID, require_json
from ..graphs.common import PositiveID, RequestBody
from ..governance.access import evaluate_targets, load_scope_rules
from .base import ToolExecutionError
from .pipeline import ingest_collection
from .process import OfflineProcessError
from .registry import TOOLS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["Tools"])
JSON = [Depends(require_json)]


class ToolRequest(RequestBody):
    arguments: dict
    node_id: PositiveID | None = None
    intent_id: PositiveID | None = None
    complete_intent: bool = False


class ToolStatus(RequestBody):
    enabled: StrictBool


def utc_now():
    return datetime.now(timezone.utc)


def task_context(conn, task_id):
    row = conn.execute(
        """
        SELECT t.id AS task_id, t.company_id, e.id AS exploration_id
        FROM tasks t JOIN explorations e ON t.exploration_id = e.id
        WHERE t.id = %s
        """, (task_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "task exploration not found")
    return row


def validate_execution_nodes(conn, exploration_id, body):
    if body.node_id is not None:
        row = conn.execute(
            "SELECT kind FROM exploration_nodes WHERE exploration_id = %s AND id = %s",
            (exploration_id, body.node_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "node not found in this task")
    if body.intent_id is not None:
        row = conn.execute(
            "SELECT kind FROM exploration_nodes WHERE exploration_id = %s AND id = %s",
            (exploration_id, body.intent_id),
        ).fetchone()
        if row is None or row["kind"] != "intent":
            raise HTTPException(422, "intent_id must refer to an intent in this task")


def insert_usage(conn, *, tool_key, task_id, exploration_id, node_id, intent_id, status,
                 result, error, duration_ms, started_at, finished_at):
    return conn.execute(
        """
        INSERT INTO tool_usage (
            tool_key, task_id, exploration_id, node_id, intent_id, status,
            result, error, duration_ms, started_at, finished_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            tool_key, task_id, exploration_id, node_id, intent_id, status,
            Jsonb(result) if result is not None else None,
            error, duration_ms, started_at, finished_at,
        ),
    ).fetchone()


def record_failure(database, context, tool_key, body, error, started_at, duration_ms):
    try:
        with database.connect() as conn:
            insert_usage(
                conn,
                tool_key=tool_key,
                task_id=context["task_id"],
                exploration_id=context["exploration_id"],
                node_id=body.node_id,
                intent_id=body.intent_id,
                status="error",
                result=None,
                error=(error or "").replace("\x00", "")[:4000],
                duration_ms=duration_ms,
                started_at=started_at,
                finished_at=utc_now(),
            )
    except Exception:
        logger.exception("failed to record tool error", extra={"tool_key": tool_key})


@router.get("/tools")
def list_tools(db: DB):
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT key, description, schema, output_schema, enabled, category
            FROM tools WHERE key = ANY(%s) ORDER BY key
            """, (list(TOOLS),),
        ).fetchall()


@router.post("/tasks/{task_id}/tools/{tool_key}/run", dependencies=JSON)
def run_tool(task_id: ResourceID, tool_key: str, body: ToolRequest, db: DB):
    adapter = TOOLS.get(tool_key)
    if adapter is None:
        raise HTTPException(404, "tool not found")
    try:
        arguments = adapter.input_model.model_validate(body.arguments)
        targets = adapter.targets(arguments) if adapter.targets is not None else []
    except ValidationError as exc:
        raise HTTPException(422, "arguments do not match the tool input schema") from exc
    except (ToolExecutionError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc

    with db.connect() as conn:
        context = task_context(conn, task_id)
        validate_execution_nodes(conn, context["exploration_id"], body)
        catalog = conn.execute(
            "SELECT enabled FROM tools WHERE key = %s FOR SHARE", (tool_key,),
        ).fetchone()
        if catalog is None or not catalog["enabled"]:
            raise HTTPException(403, "tool is disabled")
        rules = load_scope_rules(conn, task_id)
        decisions = evaluate_targets(rules, targets)
        denied = [decision for decision in decisions if not decision["allowed"]]
        if denied:
            started_at = utc_now()
            usage = insert_usage(
                conn,
                tool_key=tool_key,
                task_id=task_id,
                exploration_id=context["exploration_id"],
                node_id=body.node_id,
                intent_id=body.intent_id,
                status="rejected",
                result=None,
                error="target is outside the task scope",
                duration_ms=0,
                started_at=started_at,
                finished_at=started_at,
            )
            logger.warning(
                "tool rejected by scope",
                extra={"task_id": task_id, "tool_key": tool_key, "usage_id": usage["id"]},
            )
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "target is outside the task scope",
                    "usage_id": usage["id"],
                    "targets": decisions,
                },
            )

    started_at = utc_now()
    started = time.perf_counter()
    try:
        raw = adapter.run(arguments)
        output = adapter.output_model.model_validate(raw).model_dump(mode="json")
    except OfflineProcessError as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        record_failure(db, context, tool_key, body, str(exc), started_at, duration_ms)
        raise HTTPException(503, str(exc)) from exc
    except ToolExecutionError as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        record_failure(db, context, tool_key, body, str(exc), started_at, duration_ms)
        raise HTTPException(502, str(exc)) from exc
    except ValidationError as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        record_failure(db, context, tool_key, body, "tool output did not match its schema", started_at, duration_ms)
        raise HTTPException(502, "tool output did not match its schema") from exc
    except Exception as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        logger.exception("tool execution failed", extra={"task_id": task_id, "tool_key": tool_key})
        record_failure(db, context, tool_key, body, "tool execution failed", started_at, duration_ms)
        raise HTTPException(500, "tool execution failed") from exc
    duration_ms = int((time.perf_counter() - started) * 1000)

    with db.connect() as conn:
        usage = insert_usage(
            conn,
            tool_key=tool_key,
            task_id=task_id,
            exploration_id=context["exploration_id"],
            node_id=body.node_id,
            intent_id=body.intent_id,
            status="success",
            result=output,
            error=None,
            duration_ms=duration_ms,
            started_at=started_at,
            finished_at=utc_now(),
        )
        ingest = None
        if adapter.category == "collection":
            ingest = ingest_collection(
                conn,
                task_id=task_id,
                task_company_id=context["company_id"],
                exploration_id=context["exploration_id"],
                tool_key=tool_key,
                usage_id=usage["id"],
                result=output,
                intent_id=body.intent_id,
            )
        if body.complete_intent and body.intent_id is not None:
            conn.execute(
                """
                UPDATE exploration_nodes SET state = 'done', completed_at = COALESCE(completed_at, now())
                WHERE exploration_id = %s AND id = %s AND kind = 'intent'
                """, (context["exploration_id"], body.intent_id),
            )
        conn.execute(
            """
            INSERT INTO activity (
                exploration_id, node_id, kind, summary, tool, tool_use_id, metadata
            ) VALUES (%s, %s, 'tool_run', %s, %s, %s, %s)
            """,
            (
                context["exploration_id"], body.node_id or body.intent_id,
                f"Ran tool {tool_key}", tool_key, str(usage["id"]),
                Jsonb({"tool_usage_id": usage["id"], "status": "success"}),
            ),
        )
    logger.info(
        "tool run",
        extra={"task_id": task_id, "tool_key": tool_key, "usage_id": usage["id"], "status": "success"},
    )
    return {
        "tool_key": tool_key,
        "usage_id": usage["id"],
        "status": "success",
        "duration_ms": duration_ms,
        "result": output,
        "ingest": ingest,
    }


@router.get("/tasks/{task_id}/tool-usage")
def list_usage(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        task_context(conn, task_id)
        return conn.execute(
            "SELECT * FROM tool_usage WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
            (task_id, after_id, limit),
        ).fetchall()


@router.put("/tools/{tool_key}/status", dependencies=JSON)
def update_tool_status(tool_key: str, body: ToolStatus, db: DB):
    if tool_key not in TOOLS:
        raise HTTPException(404, "tool not found")
    with db.connect() as conn:
        row = conn.execute(
            """
            UPDATE tools SET enabled = %s WHERE key = %s
            RETURNING key, description, schema, output_schema, enabled, category
            """, (body.enabled, tool_key),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "tool not found")
        return row
