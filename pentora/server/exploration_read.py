"""ARTEX-shaped read API for exploration graphs and paged node records."""

from fastapi import APIRouter, Depends, HTTPException, Request

from pentora.server.api import MAX_ID, ResourceID, require_json

from pentora.graphs.common import RequestBody
from pentora.graphs.exploration.models import AssetNodeReferences

from pentora.server.exploration import Graph

router = APIRouter(prefix="/api", tags=["Exploration Graph"])


class ActiveTaskWrite(RequestBody):
    id: str


@router.post("/active", dependencies=[Depends(require_json)])
def select_active_task(body: ActiveTaskWrite, request: Request, service: Graph):
    task_id = service.select_active_task(body.id)
    request.app.state.active_task_id = task_id
    return {"active": str(task_id)}


@router.get("/exploration/graph")
def graph(request: Request, service: Graph, task: str = ""):
    return service.graph(task, active=getattr(request.app.state, "active_task_id", None))


@router.get("/exploration/nodes")
def nodes_page(
    request: Request, service: Graph, task: str = "", page: int = 1, size: int = 20,
    kind: str = "", state: str = "", q: str = "", order: str = "",
):
    return service.nodes_page(task, page, size, kind, state, q, order, active=getattr(request.app.state, "active_task_id", None))


@router.get("/tasks/{task_id}/asset-refs", response_model=AssetNodeReferences, response_model_exclude_none=True)
def asset_references(task_id: ResourceID, service: Graph, asset_id: str = ""):
    if not asset_id.isdecimal() or len(asset_id) > 19 or not 0 < int(asset_id) <= MAX_ID:
        raise HTTPException(400, "asset_id required")
    return service.asset_references(task_id, int(asset_id))
