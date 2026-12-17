"""Request models for manual exploration records."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from ..common import Description, Label, PositiveID, RequestBody, validate_json

STATES_BY_KIND = {
    "begin": {"open"},
    "goal": {"open", "met", "abandoned"},
    "intent": {"open", "running", "paused", "done", "blocked", "exhausted", "stopped", "deleted"},
    "fact": {"confirmed", "dismissed", "origin"},
    "finding": {"candidate", "confirmed", "dismissed"},
    "hint": {"active", "consumed"},
    "digest": {"active", "superseded"},
}
EdgeKind = Literal["derived_from", "proves", "covers", "spawns", "yields"]
NodeState = Literal[
    "open", "met", "abandoned", "running", "paused", "done", "blocked", "exhausted",
    "stopped", "deleted", "confirmed", "dismissed", "origin", "active", "consumed",
    "candidate", "superseded",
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


class AssetNodeReference(BaseModel):
    id: int
    kind: Literal["intent", "fact", "finding"]
    state: NodeState
    summary: str
    source_task_id: str | None = None
    inherited: Literal[True] | None = None


class AssetNodeReferences(BaseModel):
    intents: list[AssetNodeReference]
    facts: list[AssetNodeReference]
    findings: list[AssetNodeReference]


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
    payload: dict = Field(default_factory=dict)
    priority: Annotated[int, Field(ge=-(2**31), le=2**31 - 1)] = 0
    origin: Label | None = None
    blocked_reason: Label | None = None
    anchor_asset_ids: Annotated[list[PositiveID], Field(max_length=100)] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_state(self):
        validate_json(self.payload)
        if self.state not in STATES_BY_KIND[self.kind]:
            raise ValueError("state is incompatible with node kind")
        return self


class NodePatch(RequestBody):
    state: NodeState | None = None
    payload: dict | None = None
    blocked_reason: Label | None = None
    anchor_asset_ids: Annotated[list[PositiveID], Field(max_length=100)] = Field(default_factory=list)

    @model_validator(mode="after")
    def reject_explicit_null(self):
        validate_json(self.payload)
        for field in ("state", "payload"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class GoalWrite(RequestBody):
    text: Annotated[Description, Field(min_length=1)]
    vulnclass: Description = ""

    def payload(self):
        return {"text": self.text, **({"vulnclass": self.vulnclass} if self.vulnclass else {})}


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
