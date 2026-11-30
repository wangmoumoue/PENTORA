"""HTTP API for human-invoked offline utilities."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import StrictBool, ValidationError

from ..api import DB, Cursor, PageSize, ResourceID, require_json
from ..graphs.common import RequestBody
from .offline import OFFLINE_TOOLS
from .process import OfflineProcessError

router = APIRouter(prefix="/api", tags=["Offline Tools"])
JSON = [Depends(require_json)]


class ToolRequest(RequestBody):
    arguments: dict


class ToolStatus(RequestBody):
    enabled: StrictBool


def task_context(conn, task_id):
    row = conn.execute("SELECT id FROM explorations WHERE task_id = %s", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "task exploration not found")
    return row["id"]


@router.get("/tools")
def list_tools(db: DB):
    with db.connect() as conn:
        return conn.execute(
            "SELECT key, description, schema, enabled FROM tools WHERE key = ANY(%s) ORDER BY key",
            (list(OFFLINE_TOOLS),),
        ).fetchall()


@router.post("/tasks/{task_id}/tools/{tool_key}/run", dependencies=JSON)
def run_tool(task_id: ResourceID, tool_key: str, body: ToolRequest, db: DB):
    adapter = OFFLINE_TOOLS.get(tool_key)
    if adapter is None:
        raise HTTPException(404, "offline tool not found")
    try:
        arguments = adapter.input_model.model_validate(body.arguments)
    except ValidationError as exc:
        raise HTTPException(422, "arguments do not match the tool input schema") from exc
    with db.connect() as conn:
        exp_id = task_context(conn, task_id)
        catalog = conn.execute(
            "SELECT enabled FROM tools WHERE key = %s FOR SHARE", (tool_key,),
        ).fetchone()
        if catalog is None or not catalog["enabled"]:
            raise HTTPException(403, "offline tool is disabled")
        try:
            result = adapter.run(arguments)
        except OfflineProcessError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        usage = conn.execute(
            """
            INSERT INTO tool_usage (tool_key, task_id, exploration_id) VALUES (%s, %s, %s)
            RETURNING id
            """, (tool_key, task_id, exp_id),
        ).fetchone()
    return {"tool_key": tool_key, "usage_id": usage["id"], "result": result}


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
    if tool_key not in OFFLINE_TOOLS:
        raise HTTPException(404, "offline tool not found")
    with db.connect() as conn:
        row = conn.execute(
            """
            UPDATE tools SET enabled = %s WHERE key = %s
            RETURNING key, description, schema, enabled
            """, (body.enabled, tool_key),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "offline tool not found")
        return row
