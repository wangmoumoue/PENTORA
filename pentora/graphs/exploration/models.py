"""Request models for manual exploration records."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from ..common import Description, Label, PositiveID, RequestBody

STATES_BY_KIND = {
    "begin": {"open"},
    "goal": {"open", "met", "abandoned"},
    "intent": {"open", "running", "paused", "done", "blocked", "exhausted", "stopped", "deleted"},
    "fact": {"confirmed", "dismissed", "origin"},
    "finding": {"confirmed", "dismissed"},
    "hint": {"active", "consumed"},
    "digest": {"active", "superseded"},
}
EdgeKind = Literal["derived_from", "proves", "covers", "spawns", "yields"]
IntentState = Literal["open", "running", "paused", "done", "blocked", "exhausted", "stopped", "deleted"]
NodeState = Literal[
    "open", "met", "abandoned", "running", "paused", "done", "blocked", "exhausted",
    "stopped", "deleted", "confirmed", "dismissed", "origin", "active", "consumed",
    "superseded",
]


NodeKind = Literal["begin", "goal", "intent", "fact", "finding", "hint", "digest"]


class ExplorationRecord(BaseModel):
    id: int
    description: str | None
    goal: str
    status: Literal["open", "achieved", "failed"]
    created_at: datetime
    updated_at: datetime
    round_no: int


class NodeRecord(BaseModel):
    id: int
    exploration_id: int
    kind: NodeKind
    payload: dict
    priority: int
    state: NodeState
    origin: str | None
    owner: str | None
    blocked_reason: str | None
    delete_reason: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    content_version: int
    cold_since_round: int | None
    last_heartbeat_at: datetime | None


class EdgeRecord(BaseModel):
    exploration_id: int
    src_id: int
    dst_id: int
    rel: EdgeKind
    created_at: datetime


class AnchorRecord(BaseModel):
    node_id: int
    asset_id: int


class GraphAnchor(AnchorRecord):
    type: str
    identifier: str


class GraphSnapshot(BaseModel):
    exploration: ExplorationRecord
    nodes: list[NodeRecord]
    edges: list[EdgeRecord]
    anchors: list[GraphAnchor]


class ExplorationStatus(RequestBody):
    status: Literal["open", "achieved", "failed"]


class NodeWrite(RequestBody):
    kind: NodeKind
    state: NodeState
    summary: Label
    detail: Description = ""

    priority: Annotated[int, Field(ge=-(2**31), le=2**31 - 1)] = 0
    origin: Label | None = None
    owner: Label | None = None
    blocked_reason: Description | None = None
    delete_reason: Description | None = None
    tool_key: Label | None = None
    arguments: dict = Field(default_factory=dict)
    anchor_asset_ids: Annotated[list[PositiveID], Field(max_length=100)] = Field(default_factory=list)
    depends_on: Annotated[list[PositiveID], Field(max_length=50)] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_state(self):
        if self.state not in STATES_BY_KIND[self.kind]:
            raise ValueError("state is incompatible with node kind")
        return self


class EdgeWrite(RequestBody):
    src_id: PositiveID
    dst_id: PositiveID
    rel: EdgeKind

    @model_validator(mode="after")
    def check_nodes(self):
        if self.src_id == self.dst_id:
            raise ValueError("an edge requires two different nodes")
        return self


class ConstraintWrite(RequestBody):
    kind: Literal["allow", "deny"]
    text: Annotated[Description, Field(min_length=1)]


class ActivityWrite(RequestBody):
    is_error: bool = False
    node_id: PositiveID | None = None
    summary: Label
    detail: Description = ""


class IntentWrite(RequestBody):
    summary: Label
    detail: Description = ""
    state: IntentState = "open"
    origin: Label | None = None
    priority: Annotated[int, Field(ge=-(2**31), le=2**31 - 1)] = 0
    tool_key: Label | None = None
    arguments: dict = Field(default_factory=dict)
    goal_node_id: PositiveID | None = None
    anchor_asset_ids: Annotated[list[PositiveID], Field(max_length=100)] = Field(default_factory=list)
    depends_on: Annotated[list[PositiveID], Field(max_length=50)] = Field(default_factory=list)


class IntentClaim(RequestBody):
    owner: Label


class IntentHeartbeat(RequestBody):
    token: Label


class IntentSettle(RequestBody):
    token: Label
    state: IntentState
    reason: Description = ""


class IntentUpdate(RequestBody):
    state: IntentState | None = None
    summary: Label | None = None
    detail: Description | None = None
    priority: Annotated[int, Field(ge=-(2**31), le=2**31 - 1)] | None = None
    blocked_reason: Description | None = None
    delete_reason: Description | None = None
    tool_key: Label | None = None
    arguments: dict | None = None
    depends_on: Annotated[list[PositiveID] | None, Field(max_length=50)] = None
