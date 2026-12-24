"""场景无关的材料、目标、工作和观察模型。"""

from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from collections.abc import Mapping
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints, field_validator, model_validator

Scalar = str | int | bool | None
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_ID = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    return sha256(canonical(value).encode()).hexdigest()


def thaw(value):
    """把模型解析后的只读容器转成普通 JSON 值，仅用于本地校验。"""
    if isinstance(value, dict) or hasattr(value, "items"):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _ModelDraft(_Record):
    """可由模型生成的严格对象；所有属性均为必填。"""


def _scalar(value):
    return value is None or type(value) in (str, int, bool)


@dataclass(frozen=True, slots=True)
class MockTable:
    """一组已审核的表格行；第一列是唯一、稳定的记录标识。"""

    name: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Scalar, ...], ...]

    def __post_init__(self):
        if (type(self.name) is not str or not _NAME.fullmatch(self.name)
                or type(self.columns) is not tuple or not self.columns
                or any(type(c) is not str or not _NAME.fullmatch(c) for c in self.columns)
                or len(set(self.columns)) != len(self.columns)
                or type(self.rows) is not tuple):
            raise ValueError("invalid mock table")
        seen = set()
        for row in self.rows:
            if (type(row) is not tuple or len(row) != len(self.columns)
                    or any(not _scalar(v) for v in row)
                    or type(row[0]) is not str or not row[0].strip()
                    or row[0] in seen):
                raise ValueError("invalid mock row")
            seen.add(row[0])

    def records(self):
        return tuple(dict(zip(self.columns, row)) for row in self.rows)


@dataclass(frozen=True, slots=True)
class MockData:
    """显式审核后的本地快照。对象中不包含路径、连接或未批准的行列。"""

    dataset_id: str
    revision: str
    tables: tuple[MockTable, ...]

    def __post_init__(self):
        if (type(self.dataset_id) is not str or not _ID.fullmatch(self.dataset_id)
                or type(self.revision) is not str or not self.revision.strip()
                or type(self.tables) is not tuple or not self.tables
                or any(type(t) is not MockTable for t in self.tables)
                or len({t.name for t in self.tables}) != len(self.tables)):
            raise ValueError("invalid mock data")

    @property
    def digest(self):
        return digest(dict(
            dataset_id=self.dataset_id,
            revision=self.revision,
            tables=[dict(name=t.name, columns=list(t.columns), rows=[list(r) for r in t.rows])
                    for t in self.tables],
        ))

    def table(self, name):
        for table in self.tables:
            if table.name == name:
                return table
        raise KeyError(name)

    def column_names(self, table):
        return self.table(table).columns

    def overview(self):
        # 只列结构，不把数据值、标准答案或隐藏 oracle 放进规划上下文。
        return dict(dataset_id=self.dataset_id, revision=self.revision, tables=[
            dict(name=t.name, columns=list(t.columns), rows=len(t.rows)) for t in self.tables
        ])


@dataclass(frozen=True, slots=True)
class MaterialCase:
    """调用方预先审核的任务原文、授权别名、约束和材料。"""

    case_id: str
    version: str
    goal: str
    description: str
    scopes: tuple[tuple[str, str, str], ...]
    constraints: tuple[tuple[str, str], ...]
    data: MockData
    required_results: tuple[dict, ...] = ()

    def __post_init__(self):
        if (type(self.case_id) is not str or not _ID.fullmatch(self.case_id)
                or type(self.version) is not str or not self.version.strip()
                or type(self.goal) is not str or not self.goal.strip()
                or type(self.description) is not str
                or type(self.scopes) is not tuple or not self.scopes
                or type(self.constraints) is not tuple or type(self.data) is not MockData
                or any(type(row) is not tuple or len(row) != 3 or not all(type(v) is str and v.strip() for v in row)
                       for row in self.scopes)
                or any(type(row) is not tuple or len(row) != 2 or not all(type(v) is str and v.strip() for v in row)
                       for row in self.constraints)
                or len({a for a, _, _ in self.scopes}) != len(self.scopes)
                or any(kind not in ("allow", "deny") for kind, _ in self.constraints)
                or len({text for _, text in self.constraints}) != len(self.constraints)):
            raise ValueError("invalid material case")
        if type(self.required_results) is not tuple or not self.required_results:
            raise ValueError("invalid material case")
        normalized = []
        for record in self.required_results:
            if not isinstance(record, Mapping) or set(record.keys()) != {"goal_ordinal", "acceptance_key"}:
                raise ValueError("invalid material case")
            ordinal, key = record["goal_ordinal"], record["acceptance_key"]
            if (type(ordinal) is not int or ordinal <= 0
                    or type(key) is not str or not key.strip()):
                raise ValueError("invalid material case")
            normalized.append(MappingProxyType({"goal_ordinal": ordinal, "acceptance_key": key}))
        keys = [(r["goal_ordinal"], r["acceptance_key"]) for r in normalized]
        if len(keys) != len(set(keys)):
            raise ValueError("invalid material case")
        object.__setattr__(self, "required_results", tuple(normalized))

    def check(self, task, config):
        if (task["goal"], task["description"]) != (self.goal, self.description):
            raise ValueError("input_review")
        if any((kind, value) not in config.scope for _, kind, value in self.scopes):
            raise ValueError("scope_review")
        if config.constraints != self.constraints:
            raise ValueError("constraint_review")


class MaterialGoalDraft(_ModelDraft):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
    purpose: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
    deliverables: Annotated[list[str], Field(min_length=1, max_length=16)]
    source_quote: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]

    @model_validator(mode="after")
    def check_items(self):
        if any(not item.strip() or len(item) > 256 for item in self.deliverables):
            raise ValueError("invalid deliverable")
        return self


class MaterialGoalsDraft(_ModelDraft):
    needs_review: bool
    review_codes: list[str]
    goals: Annotated[list[MaterialGoalDraft], Field(max_length=8)]


class MaterialWorkDraft(_ModelDraft):
    """模型只描述要核对的问题和参数，不提供工作编号或答案。"""

    goal_ordinal: Annotated[int, Field(ge=1, le=8)]
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    operation: Literal["read_rows", "count_rows", "missing_fields", "compare_fields", "summarize_results"]
    table: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    fields: Annotated[list[str], Field(max_length=16)]
    left_table: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    left_key: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    left_field: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    right_table: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    right_key: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    right_field: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    result_ids: Annotated[list[int], Field(max_length=16)]


class MaterialPlanDraft(_ModelDraft):
    decision: Literal["dispatch", "review", "finish"]
    items: Annotated[list[MaterialWorkDraft], Field(max_length=4)]
    result_refs: Annotated[list[int], Field(max_length=32)]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]


class MaterialWorkerDraft(_ModelDraft):
    action: Literal["read", "answer", "review"]
    table: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
    page: Annotated[int, Field(ge=1, le=8)]
    answer_json: str
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]


class WorkSpec(_Record):
    """宿主规范化后的工作规格；不是模型原始输出。"""

    goal_id: PositiveInt
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    operation: Literal["read_rows", "count_rows", "missing_fields", "compare_fields", "summarize_results"]
    table: str = ""
    fields: tuple[str, ...] = ()
    left_table: str = ""
    left_key: str = ""
    left_field: str = ""
    right_table: str = ""
    right_key: str = ""
    right_field: str = ""
    result_ids: tuple[PositiveInt, ...] = ()

    @field_validator("fields", "result_ids", mode="before")
    @classmethod
    def _tuple(cls, value):
        if value is None:
            return ()
        if isinstance(value, str) or not isinstance(value, (list, tuple)):
            raise ValueError("invalid work spec collection")
        return tuple(value)

    @property
    def fingerprint(self):
        return digest(self.model_dump(mode="json"))

    @property
    def acceptance_key(self):
        return digest(self.model_dump(mode="json", exclude={"question", "goal_id"}))


@dataclass(frozen=True, slots=True)
class MaterialObservation:
    call_id: str
    ref: str
    work_id: int
    table: str
    page: int
    page_size: int
    status: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Scalar, ...], ...]
    more: bool
    total: int

    @property
    def value_digest(self):
        return digest([self.table, self.page, self.page_size, list(self.columns),
                       [list(row) for row in self.rows], self.more, self.total])

    def public(self):
        return {
            "ref": self.ref, "table": self.table, "page": self.page, "page_size": self.page_size, "status": self.status,
            "columns": list(self.columns),
            "rows": [dict(zip(self.columns, row)) for row in self.rows],
            "more": self.more, "total": self.total,
        }

    def record(self):
        return {
            "call_id": self.call_id, "ref": self.ref, "work_id": self.work_id,
            "table": self.table, "page": self.page, "page_size": self.page_size, "status": self.status,
            "columns": list(self.columns), "rows": [list(row) for row in self.rows],
            "more": self.more, "total": self.total, "value_digest": self.value_digest,
        }


@dataclass(frozen=True, slots=True)
class MaterialGoal:
    task_id: int
    run_id: int
    exploration_id: int
    node_id: int
    ordinal: int
    text: str
    purpose: str
    deliverables: tuple[str, ...]
    source_field: str
    source_start: int
    source_end: int
    source_quote: str
    content_version: int
    source: str
