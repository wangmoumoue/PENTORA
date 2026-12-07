"""HTTP routes for manual task lifecycle and activity."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..api import Cursor, PageSize, ResourceID, require_json
from ..collaboration.notifications import NotificationService
from ..graphs.common import Label, PositiveID
from .service import TaskService

router = APIRouter(prefix="/api/tasks", tags=["Tasks"])


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = ""
    goal: str
    scope: str
    description: str = ""
    environment: str = "lab"
    environment_config: dict = Field(default_factory=dict)
    category_id: PositiveID | None = None
    company_id: PositiveID | None = None
    timeout_seconds: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0
    plan_heartbeat_seconds: Annotated[int, Field(ge=0, le=2**31 - 1)] = 300
    plan_quiet_mode: bool = True
    coverage_enabled: bool = True
    target_gate: bool = False
    parent_ref: Label | None = None


class TaskEnvironmentWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: str = "lab"
    config: dict = Field(default_factory=dict)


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
def control_task(task_id: ResourceID, body: TaskControl, request: Request, tasks: Tasks):
    result = tasks.control(task_id, body.action)
    supervisor = getattr(request.app.state, "supervisor", None)
    if supervisor is not None:
        if body.action == "pause":
            supervisor.pause(task_id)
        elif body.action == "stop":
            supervisor.stop(task_id)
        else:
            supervisor.wake(task_id)
    try:
        NotificationService(tasks.database).create(
            task_id, "task_status", f"任务状态更新为 {result['status']}",
            f"action={body.action}",
        )
    except Exception:
        pass
    return result

@router.get("/{task_id}/activity")
def task_activity(task_id: ResourceID, tasks: Tasks, after_id: Cursor = 0, limit: PageSize = 50):
    return tasks.activity(task_id, after_id, limit)


@router.patch("/{task_id}", dependencies=[Depends(require_json)])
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


@router.get("/{task_id}/environment")
def get_environment(task_id: ResourceID, tasks: Tasks):
    return tasks.get_environment(task_id)


@router.put("/{task_id}/environment", dependencies=[Depends(require_json)])
def update_environment(task_id: ResourceID, body: TaskEnvironmentWrite, tasks: Tasks):
    try:
        return tasks.update_environment(task_id, body.environment, body.config)
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "environment must contain valid Unicode") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/{task_id}/context")
def task_context(task_id: ResourceID, tasks: Tasks):
    return tasks.context(task_id)
