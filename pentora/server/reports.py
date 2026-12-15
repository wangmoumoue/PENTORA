"""Task report HTTP API."""

from fastapi import APIRouter, Depends, HTTPException

from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.collaboration.reports import ReportService

router = APIRouter(prefix="/api", tags=["Reports"])
JSON = [Depends(require_json)]


def _call(call):
    try:
        return call()
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


@router.get("/tasks/{task_id}/reports")
def list_reports(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 20):
    return _call(lambda: ReportService(db).list(task_id, after_id, limit))


@router.post("/tasks/{task_id}/reports", status_code=201, dependencies=JSON)
def create_report(task_id: ResourceID, db: DB):
    return _call(lambda: ReportService(db).create(task_id))


@router.get("/tasks/{task_id}/reports/{report_id}")
def get_report(task_id: ResourceID, report_id: ResourceID, db: DB):
    return _call(lambda: ReportService(db).get(task_id, report_id))
