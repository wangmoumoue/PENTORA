"""HTTP API for the built-in tool catalog and the unified execution entry."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import StrictBool

from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import PositiveID, RequestBody
from pentora.tools.executor import (
    ToolArgumentsInvalid,
    ToolDisabled,
    ToolExecutionFailed,
    ToolExecutor,
    ToolIntentInvalid,
    ToolNodeInvalid,
    ToolNotFound,
    ToolPolicyDenied,
    ToolScopeDenied,
)
from pentora.tools.registry import TOOLS

router = APIRouter(prefix="/api", tags=["Tools"])
JSON = [Depends(require_json)]


class ToolRequest(RequestBody):
    arguments: dict
    node_id: PositiveID | None = None
    intent_id: PositiveID | None = None
    complete_intent: bool = False


class ToolStatus(RequestBody):
    enabled: StrictBool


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
    executor = ToolExecutor(db)
    try:
        return executor.run(
            task_id,
            tool_key,
            body.arguments,
            node_id=body.node_id,
            intent_id=body.intent_id,
            complete_intent=body.complete_intent,
            actor="api",
        )
    except ToolPolicyDenied as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc), "usage_id": exc.usage_id, "status": "blocked"},
        )
    except ToolScopeDenied as exc:
        return JSONResponse(
            status_code=403,
            content={
                "detail": "target is outside the task scope",
                "usage_id": exc.usage_id,
                "targets": exc.decisions,
            },
        )
    except (ToolNotFound, ToolNodeInvalid) as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ToolDisabled, ToolArgumentsInvalid, ToolIntentInvalid) as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except ToolExecutionFailed as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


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
