"""HTTP routes for manual task lifecycle and activity."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from ..api import Cursor, PageSize, ResourceID, require_json
from .service import TaskService

router = APIRouter(prefix="/api/tasks", tags=["Tasks"])


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    goal: str
    scope: str
    description: str = ""


class TaskControl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["start", "pause", "resume", "stop"]


def task_service(request: Request) -> TaskService:
    return request.app.state.tasks


Tasks = Annotated[TaskService, Depends(task_service)]


@router.post("", status_code=201, dependencies=[Depends(require_json)])
def create_task(body: TaskCreate, tasks: Tasks):
    try:
        return tasks.create(body.model_dump())
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "task fields must contain valid Unicode") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

@router.get("")
def list_tasks(tasks: Tasks, after_id: Cursor = 0, limit: PageSize = 50):
    return tasks.list(after_id, limit)

@router.get("/{task_id}")
def get_task(task_id: ResourceID, tasks: Tasks):
    return tasks.get(task_id)

@router.post("/{task_id}/control", dependencies=[Depends(require_json)])
def control_task(task_id: ResourceID, body: TaskControl, tasks: Tasks):
    return tasks.control(task_id, body.action)

@router.get("/{task_id}/activity")
def task_activity(task_id: ResourceID, tasks: Tasks, after_id: Cursor = 0, limit: PageSize = 50):
    return tasks.activity(task_id, after_id, limit)
