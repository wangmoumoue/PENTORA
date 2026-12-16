"""Persistent task data and the public request contract."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from ..graphs.common import Description, Label, PositiveID, RequestBody


class TaskStatus(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    TIMEOUT = "timeout"


class Task(BaseModel):
    id: int
    exploration_id: int
    run_id: int | None
    name: str
    description: str
    goal: str
    status: TaskStatus
    paused: bool
    end_reason: str
    timeout_seconds: int
    llm_profile_id: int | None
    company_id: int | None
    category_id: int | None
    coverage_enabled: bool
    created_at: datetime
    updated_at: datetime
    first_run_at: datetime | None
    deadline_at: datetime | None
    paused_at: datetime | None
    completed_at: datetime | None


class ScopeRule(RequestBody):
    kind: Literal["root_domain", "subdomain", "ip", "cidr"]
    value: Label
    reason: Description = ""


class Constraint(RequestBody):
    kind: Literal["allow", "deny"]
    text: Annotated[Description, Field(min_length=1)]


class TaskCreateRequest(RequestBody):
    goal: Annotated[Description, Field(min_length=1)]
    name: Label = "Untitled"
    description: Description = ""
    company_id: PositiveID | None = None
    category_id: PositiveID | None = None
    llm_profile_id: PositiveID | None = None
    timeout_seconds: int = Field(default=0, strict=True, ge=0, le=2**31 - 1)
    coverage_enabled: bool = True
    scope: list[ScopeRule] = Field(default_factory=list, max_length=500)
    constraints: list[Constraint] = Field(default_factory=list, max_length=100)


class TaskEditRequest(RequestBody):
    name: Label | None = None
    description: Description | None = None

    @model_validator(mode="after")
    def check_changes(self):
        if self.name is None and self.description is None:
            raise ValueError("supply a name or description")
        return self


class StopRequest(RequestBody):
    reason: Label
