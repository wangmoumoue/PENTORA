"""Stage 9 collaboration and result-delivery HTTP API."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field

from ..api import DB, Cursor, PageSize, ResourceID, require_json
from ..graphs.common import Label, RequestBody
from .archive import ArchiveService
from .enrichment import EnrichmentService
from .mcp import MCPServerWrite, MCPService
from .notifications import NotificationService
from .reports import ReportService
from .side_questions import SideQuestionService, SideQuestionWrite
from .skills import SkillService, SkillWrite

router = APIRouter(prefix="/api", tags=["Collaboration"])
JSON = [Depends(require_json)]


class EnrichmentRequest(RequestBody):
    tool_key: Label | None = None


def _call(call):
    try:
        return call()
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


# Skills -----------------------------------------------------------------
@router.get("/skills")
def list_skills(db: DB, after_key: str = "", limit: PageSize = 50):
    return SkillService(db).list(after_key, limit)


@router.post("/skills", status_code=201, dependencies=JSON)
def create_skill(body: SkillWrite, db: DB):
    return _call(lambda: SkillService(db).upsert(body))


@router.put("/skills/{skill_key}", dependencies=JSON)
def update_skill(skill_key: str, body: SkillWrite, db: DB):
    if body.key != skill_key:
        raise HTTPException(422, "skill key must match the path")
    return _call(lambda: SkillService(db).upsert(body))


@router.delete("/skills/{skill_key}", status_code=204)
def delete_skill(skill_key: str, db: DB):
    if SkillService(db).delete(skill_key) is None:
        raise HTTPException(404, "skill not found")
    return Response(status_code=204)


@router.post("/skills/{skill_key}/use", dependencies=JSON)
def use_skill(skill_key: str, db: DB, task_id: Annotated[int, Query(ge=1)] | None = None):
    return _call(lambda: SkillService(db).record_use(skill_key, task_id))


# Side questions ---------------------------------------------------------
@router.get("/tasks/{task_id}/side-questions")
def list_side_questions(task_id: ResourceID, request: Request, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _call(lambda: SideQuestionService(db, getattr(request.app.state, "llm", None)).list(
        task_id, after_id, limit,
    ))


@router.post("/tasks/{task_id}/side-questions", status_code=201, dependencies=JSON)
def ask_side_question(task_id: ResourceID, body: SideQuestionWrite, request: Request, db: DB):
    return _call(lambda: SideQuestionService(db, getattr(request.app.state, "llm", None)).ask(
        task_id, body.question,
    ))


# Reports ----------------------------------------------------------------
@router.get("/tasks/{task_id}/reports")
def list_reports(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 20):
    return _call(lambda: ReportService(db).list(task_id, after_id, limit))


@router.post("/tasks/{task_id}/reports", status_code=201, dependencies=JSON)
def create_report(task_id: ResourceID, db: DB):
    return _call(lambda: ReportService(db).create(task_id))


@router.get("/tasks/{task_id}/reports/{report_id}")
def get_report(task_id: ResourceID, report_id: ResourceID, db: DB):
    return _call(lambda: ReportService(db).get(task_id, report_id))


# Archive ----------------------------------------------------------------
@router.get("/tasks/{task_id}/archive")
def get_archive(task_id: ResourceID, db: DB):
    return _call(lambda: ArchiveService(db).get(task_id))


@router.post("/tasks/{task_id}/archive", dependencies=JSON)
def create_archive(task_id: ResourceID, db: DB):
    return _call(lambda: ArchiveService(db).create(task_id))


@router.get("/archives")
def list_archives(db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return ArchiveService(db).list(after_id, limit)


# Notifications ----------------------------------------------------------
@router.get("/notifications")
def list_notifications(
    db: DB, task_id: Annotated[int, Query(ge=1)] | None = None,
    after_id: Cursor = 0, limit: PageSize = 50, unread_only: bool = False,
):
    return NotificationService(db).list(task_id, after_id, limit, unread_only)


@router.post("/notifications/{notification_id}/read", dependencies=JSON)
def read_notification(notification_id: ResourceID, db: DB):
    return _call(lambda: NotificationService(db).mark_read(notification_id))


# Asset enrichment -------------------------------------------------------
@router.post("/tasks/{task_id}/assets/{asset_id}/enrich", dependencies=JSON)
def enrich_asset(task_id: ResourceID, asset_id: ResourceID, body: EnrichmentRequest, db: DB):
    return _call(lambda: EnrichmentService(db).enqueue(task_id, asset_id, body.tool_key))


@router.get("/tasks/{task_id}/enrichment-jobs")
def list_enrichment_jobs(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _call(lambda: EnrichmentService(db).list(task_id, after_id, limit))


# MCP --------------------------------------------------------------------
@router.get("/mcp/servers")
def list_mcp_servers(db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return MCPService(db).list(after_id, limit)


@router.post("/mcp/servers", status_code=201, dependencies=JSON)
def create_mcp_server(body: MCPServerWrite, db: DB):
    return _call(lambda: MCPService(db).create(body))


@router.put("/mcp/servers/{server_id}", dependencies=JSON)
def update_mcp_server(server_id: ResourceID, body: MCPServerWrite, db: DB):
    return _call(lambda: MCPService(db).update(server_id, body))


@router.delete("/mcp/servers/{server_id}", status_code=204)
def delete_mcp_server(server_id: ResourceID, db: DB):
    if MCPService(db).delete(server_id) is None:
        raise HTTPException(404, "MCP server not found")
    return Response(status_code=204)


@router.post("/mcp/servers/{server_id}/refresh", dependencies=JSON)
def refresh_mcp_server(server_id: ResourceID, db: DB):
    return _call(lambda: MCPService(db).refresh(server_id))


@router.get("/mcp/servers/{server_id}/tools")
def list_mcp_tools(server_id: ResourceID, db: DB):
    return MCPService(db).tools(server_id)


# LLM recorder -----------------------------------------------------------
@router.get("/llm/calls")
def list_llm_calls(
    db: DB, task_id: Annotated[int, Query(ge=1)] | None = None,
    after_id: Cursor = 0, limit: PageSize = 50,
):
    with db.connect() as conn:
        query = "SELECT * FROM llm_calls WHERE id > %s"
        params = [after_id]
        if task_id is not None:
            query += " AND task_id = %s"
            params.append(task_id)
        return conn.execute(query + " ORDER BY id LIMIT %s", [*params, limit]).fetchall()


@router.get("/llm/profiles")
def list_llm_profiles(request: Request):
    provider = getattr(request.app.state, "llm", None)
    if provider is None:
        return []
    return [{
        "model": getattr(provider, "model", "unknown"),
        "provider": type(getattr(provider, "provider", provider)).__name__,
        "enabled": True,
    }]
