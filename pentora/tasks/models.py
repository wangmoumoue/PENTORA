"""任务持久化数据模型及对外接口的请求格式。"""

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


class ScopeRule(RequestBody): #任务授权范围,分别表示根域名及其子域名，仅指定域名，仅具体ip，网段范围
    kind: Literal["root_domain", "subdomain", "ip", "cidr"]
    value: Label
    reason: Description = ""


class Constraint(RequestBody):#约束条件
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


class TaskEditRequest(RequestBody): #修改任务名称、描述或重新绑定模型配置
    name: Label | None = None
    description: Description | None = None
    llm_profile_id: PositiveID | None = None

    @model_validator(mode="after")#字段校验通过后，执行下面函数，校验是根据定义的字段类型等约束校验
    def check_changes(self):
        if (self.name is None and self.description is None
                and "llm_profile_id" not in self.model_fields_set):
            raise ValueError("supply a name, description or llm_profile_id")
        return self


class StopRequest(RequestBody):
    reason: Label
