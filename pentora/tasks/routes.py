"""HTTP routes for manual task lifecycle and activity."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..api import Cursor, PageSize, ResourceID, require_json
from ..graphs.common import Label, PositiveID
from .models import TaskRecord
from .service import TaskNotFound, TaskService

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

    action: Literal["start", "pause", "resume", "stop"]


def task_service(request: Request) -> TaskService:
    return request.app.state.tasks


Tasks = Annotated[TaskService, Depends(task_service)]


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


@router.get("/{task_id}")
def get_task(task_id: ResourceID, tasks: Tasks):
    try:
        return tasks.dto(tasks.get(task_id), include_planning=True)
    except TaskNotFound:
        return JSONResponse({"error": "task not found"}, status_code=404)

@router.post("/{task_id}/control", dependencies=[Depends(require_json)], response_model=TaskRecord, response_model_exclude_none=True)
def control_task(task_id: ResourceID, body: TaskControl, tasks: Tasks):
    return tasks.control(task_id, body.action)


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
