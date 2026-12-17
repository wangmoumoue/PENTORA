"""Task-scoped API for manual exploration records and asset coverage."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, HTTPException
from pydantic import ValidationError

from pentora.server.api import Cursor, PageSize, ResourceID, require_json
from pentora.graphs.exploration.models import (
    ActivityWrite,
    AnchorRecord,
    ConstraintWrite,
    EdgeKind,
    EdgeRecord,
    EdgeWrite,
    ExplorationRecord,
    ExplorationStatus,
    GraphSnapshot,
    NodePatch,
    NodeRecord,
    NodeWrite,
)

from pentora.graphs.exploration.service import ExplorationService


def exploration_service(request: Request):
    try:
        yield request.app.state.exploration
    except ValidationError:
        raise HTTPException(422, "invalid exploration request") from None


Graph = Annotated[ExplorationService, Depends(exploration_service)]

router = APIRouter(prefix="/api/tasks/{task_id}/exploration", tags=["Exploration Graph"])
JSON = [Depends(require_json)]


@router.get("", response_model=ExplorationRecord)
def get_exploration(task_id: ResourceID, service: Graph):
    return service.get_exploration(task_id)


@router.put("/status", dependencies=JSON, response_model=ExplorationRecord)
def update_status(task_id: ResourceID, body: ExplorationStatus, service: Graph):
    return service.update_status(task_id, body)


@router.get("/nodes", response_model=list[NodeRecord])
def list_nodes(task_id: ResourceID, service: Graph, after_id: Cursor = 0, limit: PageSize = 50):
    return service.list_nodes(task_id, after_id, limit)


@router.get("/nodes/{node_id}", response_model=NodeRecord)
def get_node(task_id: ResourceID, node_id: ResourceID, service: Graph):
    return service.get_node(task_id, node_id)


@router.post("/nodes", status_code=201, dependencies=JSON, response_model=NodeRecord)
def create_node(task_id: ResourceID, body: NodeWrite, service: Graph):
    return service.create_node(task_id, body)


@router.patch("/nodes/{node_id}", dependencies=JSON, response_model=NodeRecord)
def update_node(task_id: ResourceID, node_id: ResourceID, body: NodePatch, service: Graph):
    return service.update_node(task_id, node_id, body)


@router.delete("/nodes/{node_id}", status_code=204)
def delete_node(task_id: ResourceID, node_id: ResourceID, service: Graph):
    service.delete_node(task_id, node_id)
    return Response(status_code=204)


@router.get("/edges", response_model=list[EdgeRecord])
def list_edges(task_id: ResourceID, service: Graph, offset: Cursor = 0, limit: PageSize = 50):
    return service.list_edges(task_id, offset, limit)


@router.put("/edges", dependencies=JSON, response_model=EdgeRecord)
def add_edge(task_id: ResourceID, body: EdgeWrite, service: Graph):
    return service.add_edge(task_id, body)


@router.delete("/edges/{src_id}/{rel}/{dst_id}", status_code=204)
def delete_edge(task_id: ResourceID, src_id: ResourceID, dst_id: ResourceID, rel: EdgeKind, service: Graph):
    service.delete_edge(task_id, src_id, dst_id, rel)
    return Response(status_code=204)


@router.get("/nodes/{node_id}/anchors", response_model=list[AnchorRecord])
def list_anchors(task_id: ResourceID, node_id: ResourceID, service: Graph, after_id: Cursor = 0, limit: PageSize = 50):
    return service.list_anchors(task_id, node_id, after_id, limit)


@router.put("/nodes/{node_id}/anchors/{asset_id}", dependencies=JSON, response_model=AnchorRecord)
def add_anchor(task_id: ResourceID, node_id: ResourceID, asset_id: ResourceID, service: Graph):
    return service.add_anchor(task_id, node_id, asset_id)


@router.delete("/nodes/{node_id}/anchors/{asset_id}", status_code=204)
def delete_anchor(task_id: ResourceID, node_id: ResourceID, asset_id: ResourceID, service: Graph):
    service.delete_anchor(task_id, node_id, asset_id)
    return Response(status_code=204)


@router.get("/coverage")
def coverage(task_id: ResourceID, service: Graph, after_id: Cursor = 0, limit: PageSize = 50):
    return service.coverage(task_id, after_id, limit)


@router.get("/constraints")
def list_constraints(task_id: ResourceID, service: Graph, after_id: Cursor = 0, limit: PageSize = 50):
    return service.list_constraints(task_id, after_id, limit)


@router.post("/constraints", status_code=201, dependencies=JSON)
def create_constraint(task_id: ResourceID, body: ConstraintWrite, service: Graph):
    return service.create_constraint(task_id, body)


@router.put("/constraints/{constraint_id}", dependencies=JSON)
def update_constraint(task_id: ResourceID, constraint_id: ResourceID, body: ConstraintWrite, service: Graph):
    return service.update_constraint(task_id, constraint_id, body)


@router.delete("/constraints/{constraint_id}", status_code=204)
def delete_constraint(task_id: ResourceID, constraint_id: ResourceID, service: Graph):
    service.delete_constraint(task_id, constraint_id)
    return Response(status_code=204)


@router.get("/activity")
def list_activity(task_id: ResourceID, service: Graph, after_id: Cursor = 0, limit: PageSize = 50):
    return service.list_activity(task_id, after_id, limit)


@router.post("/activity", status_code=201, dependencies=JSON)
def record_activity(task_id: ResourceID, body: ActivityWrite, service: Graph):
    return service.record_activity(task_id, body)


@router.get("/sessions")
def list_sessions(task_id: ResourceID, service: Graph, after_seq: Cursor = 0, limit: PageSize = 50):
    return service.list_sessions(task_id, after_seq, limit)


@router.post("/sessions", status_code=201, dependencies=JSON)
def create_session(task_id: ResourceID, service: Graph):
    return service.create_session(task_id)


@router.get("/graph", response_model=GraphSnapshot)
def exploration_graph(task_id: ResourceID, service: Graph):
    return service.exploration_graph(task_id)
