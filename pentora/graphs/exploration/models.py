"""Request models for manual exploration records."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from ..common import Description, Label, PositiveID, RequestBody

STATES_BY_KIND = {
    "goal": {"open", "met", "abandoned"},
    "fact": {"confirmed", "dismissed"},
    "finding": {"confirmed", "dismissed"},
    "hint": {"active", "consumed"},
}
EdgeKind = Literal["derived_from", "proves", "covers"]


class ExplorationStatus(RequestBody):
    status: Literal["open", "achieved", "failed"]


class NodeWrite(RequestBody):
    kind: Literal["goal", "fact", "finding", "hint"]
    state: Literal["open", "met", "abandoned", "confirmed", "dismissed", "active", "consumed"]
    summary: Label
    detail: Description = ""

    priority: Annotated[int, Field(ge=-(2**31), le=2**31 - 1)] = 0
    owner: Label | None = None
    blocked_reason: Description | None = None
    delete_reason: Description | None = None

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
