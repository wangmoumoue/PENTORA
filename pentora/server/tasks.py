"""HTTP routes for manual task lifecycle and activity."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pentora.server.api import MAX_ID, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import Label, PositiveID
from pentora.tasks.manager import TaskManager
from pentora.tasks.models import TaskRecord
from pentora.tasks.service import InvalidTransition, TaskNotFound

router = APIRouter(prefix="/api/tasks", tags=["Tasks"])


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = ""
    goal: str
    description: str = ""
    category_id: PositiveID | None = None
    company_id: PositiveID | None = None
    source_task_ids: list[str] = Field(default_factory=list)
    company_ids: list[int] = Field(default_factory=list)
    timeout_seconds: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0
    plan_heartbeat_seconds: Annotated[int, Field(ge=0, le=2**31 - 1)] = 300
    plan_quiet_mode: bool = True
    coverage_enabled: bool = True
    target_gate: bool = False
    seed_first_intent: bool = False
    parent_ref: Label | None = None


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    category_id: PositiveID | None = None
    pinned: bool | None = None
    plan_quiet_mode: bool | None = None
    target_gate: bool | None = None


class TaskControl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["start", "pause", "resume", "resume_planning", "stop"]


def task_service(request: Request) -> TaskManager:
    return request.app.state.tasks


Tasks = Annotated[TaskManager, Depends(task_service)]


@router.post("", status_code=201, dependencies=[Depends(require_json)])
def create_task(body: TaskCreate, request: Request, tasks: Tasks):
    try:
        task = tasks.create(body.model_dump())
        request.app.state.active_task_id = task["id"]
        return tasks.dto(task, include_metrics=False)
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "task fields must contain valid Unicode") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("")
def list_tasks(request: Request, tasks: Tasks, company: str = ""):
    active = getattr(request.app.state, "active_task_id", None)
    company_id = None
    if company.strip():
        try:
            company_id = int(company)
        except ValueError:
            return {"tasks": [], "active": str(active) if active is not None else ""}
    return {
        "tasks": tasks.list_dtos(company_id),
        "active": str(active) if active is not None else "",
    }


class TaskBatchControl(BaseModel):
    task_ids: list[str]
    action: str


@router.post("/control/batch", dependencies=[Depends(require_json)])
def batch_control_tasks(body: TaskBatchControl, tasks: Tasks):
    if body.action not in ("pause", "resume"):
        return JSONResponse({"error": "action must be pause|resume"}, status_code=400)
    ids = {}
    for raw in body.task_ids:
        key = raw.strip()
        digits = key.removeprefix("+")
        valid = digits.isascii() and digits.isdecimal() and len(digits.lstrip("0")) <= 19
        value = int(digits.lstrip("0") or "0") if valid else 0
        task_id = value if 0 < value <= MAX_ID else None
        ids[str(task_id) if task_id is not None else key] = task_id
    if not 1 <= len(ids) <= 100:
        return JSONResponse({"error": "task_ids count must be 1-100"}, status_code=400)
    items = []
    for key, task_id in ids.items():
        item = {"id": key, "ok": False}
        if task_id is None:
            item["error"] = "bad task id"
        else:
            try:
                task = tasks.control(task_id, body.action)
                item.update(ok=True, status="queued" if task["queued"] else task["status"])
                if task["queued"]:
                    item["queued"] = True
            except TaskNotFound:
                item["error"] = "task not found"
            except InvalidTransition as exc:
                item["error"] = str(exc)
        items.append(item)
    return {"items": items}


@router.get("/{task_id}")
def get_task(task_id: ResourceID, tasks: Tasks):
    try:
        return tasks.dto(tasks.get(task_id), include_planning=True)
    except TaskNotFound:
        return JSONResponse({"error": "task not found"}, status_code=404)

@router.post("/{task_id}/control", dependencies=[Depends(require_json)], response_model=TaskRecord, response_model_exclude_none=True)
def control_task(task_id: ResourceID, body: TaskControl, tasks: Tasks):
    return tasks.control(task_id, body.action)


class TaskExtend(BaseModel):
    seconds: int


@router.post("/{task_id}/extend", dependencies=[Depends(require_json)])
def extend_task(task_id: ResourceID, body: TaskExtend, tasks: Tasks):
    if not 1 <= body.seconds <= 3600:
        return JSONResponse({"error": "seconds must be between 1 and 3600"}, status_code=400)
    try:
        return tasks.extend(task_id, body.seconds)
    except InvalidTransition as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


@router.get("/{task_id}/activity")
def task_activity(task_id: ResourceID, tasks: Tasks, after_id: Cursor = 0, limit: PageSize = 50):
    return tasks.activity(task_id, after_id, limit)


@router.patch("/{task_id}", dependencies=[Depends(require_json)], response_model=TaskRecord, response_model_exclude_none=True)
def update_task(task_id: ResourceID, body: TaskUpdate, tasks: Tasks):
    try:
        return tasks.update(task_id, body.model_dump(exclude_unset=True))
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "task name must contain valid Unicode") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete("/{task_id}", status_code=204)
def delete_task(task_id: ResourceID, tasks: Tasks):
    tasks.delete(task_id)
    return Response(status_code=204)


@router.get("/{task_id}/context")
def task_context(task_id: ResourceID, tasks: Tasks):
    context = tasks.context(task_id)
    context["task"] = TaskRecord.model_validate(context["task"]).model_dump(exclude_none=True)
    return context
