"""Manual goal records stored as exploration nodes."""

from fastapi import APIRouter, Depends

from pentora.server.api import ResourceID, require_json
from pentora.graphs.exploration.models import GoalWrite

from pentora.server.exploration import Graph

router = APIRouter(prefix="/api/tasks/{task_id}/goals", tags=["Exploration Graph"])
JSON = [Depends(require_json)]


@router.get("")
def list_goals(task_id: ResourceID, service: Graph):
    return service.list_goals(task_id)


@router.post("", dependencies=JSON)
def add_goal(task_id: ResourceID, body: GoalWrite, service: Graph):
    return service.add_goal(task_id, body)


@router.patch("/{goal_id}", dependencies=JSON)
def edit_goal(task_id: ResourceID, goal_id: ResourceID, body: GoalWrite, service: Graph):
    return service.edit_goal(task_id, goal_id, body)


@router.delete("/{goal_id}")
def delete_goal(task_id: ResourceID, goal_id: ResourceID, service: Graph):
    return service.delete_goal(task_id, goal_id)
