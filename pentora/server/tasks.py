"""HTTP adapter for task management."""

from typing import Annotated, Literal
from pydantic import BaseModel

from fastapi import APIRouter, Depends, Request, Response

from pentora.tasks.models import StopRequest, Task, TaskCreateRequest, TaskEditRequest, TaskStatus
from pentora.tasks.service import TaskService
from .api import Cursor, PageSize, ResourceID, require_json

router = APIRouter(prefix="/api/tasks", tags=["Tasks"])


def task_service(request: Request) -> TaskService:
    return request.app.state.tasks


Service = Annotated[TaskService, Depends(task_service)]
JSON = [Depends(require_json)]


@router.post("", status_code=201, dependencies=JSON)
def create(body: TaskCreateRequest, service: Service) -> Task:
    return service.create(body)


@router.get("")
def list_tasks(service: Service, after_id: Cursor = 0, limit: PageSize = 50,
               status: TaskStatus | None = None) -> list[Task]:
    return service.list(after_id, limit, status)


@router.get("/{task_id}")
def detail(task_id: ResourceID, service: Service):
    return service.detail(task_id)


@router.patch("/{task_id}", dependencies=JSON)
def edit(task_id: ResourceID, body: TaskEditRequest, service: Service) -> Task:
    return service.edit(task_id, body)


@router.post("/{task_id}/start")
def start(task_id: ResourceID, service: Service) -> Task:
    return service.control(task_id, "start")


@router.post("/{task_id}/pause")
def pause(task_id: ResourceID, service: Service) -> Task:
    return service.control(task_id, "pause")


@router.post("/{task_id}/resume")
def resume(task_id: ResourceID, service: Service) -> Task:
    return service.control(task_id, "resume")


class MainControlBody(BaseModel):
    action: Literal["add_goal", "abandon_goal", "steer_work", "kill_work"]
    goal_text: str = ""
    vulnclass: str = ""
    goal_id: int | None = None
    intent_id: int | None = None
    message: str = ""
    reason: str = ""


@router.post("/{task_id}/main/control", dependencies=JSON)
def main_control(task_id: ResourceID, body: MainControlBody, service: Service):
    return service.agent_control(task_id, body.action, goal_text=body.goal_text,
                                 vulnclass=body.vulnclass, goal_id=body.goal_id,
                                 intent_id=body.intent_id, message=body.message,
                                 reason=body.reason)


@router.post("/{task_id}/stop", dependencies=JSON)
def stop(task_id: ResourceID, body: StopRequest, service: Service) -> Task:
    return service.control(task_id, "stop", body.reason)


@router.delete("/{task_id}", status_code=204)
def delete(task_id: ResourceID, service: Service):
    service.delete(task_id)
    return Response(status_code=204)


@router.get("/{task_id}/activity")
def activity(task_id: ResourceID, service: Service, after_id: Cursor = 0, limit: PageSize = 50):
    return service.history(task_id, after_id, limit)


@router.get("/{task_id}/dashboard")
def dashboard(task_id: ResourceID, service: Service):
    return service.dashboard(task_id)


@router.get("/{task_id}/timeline")
def timeline(task_id: ResourceID, service: Service, after_id: Cursor = 0, limit: PageSize = 50):
    return service.history(task_id, after_id, limit, timeline=True)
