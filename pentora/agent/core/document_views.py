"""封闭的合成文档 MockTool。注册数据声明，禁止注入执行函数或外部资源。"""

import asyncio
import json
from dataclasses import dataclass, replace
from math import isfinite
from re import fullmatch
from types import MappingProxyType
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class Selection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    view: str = Field(min_length=1, max_length=32)
    page: int = Field(ge=1, le=8)


class Statistics(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    view: str = Field(min_length=1, max_length=32)
    measure: Literal["rows", "nonblank"]


class Listing(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    view: str = Field(min_length=1, max_length=32)
    reverse: bool


Choice = Selection | Statistics | Listing
parse_choice = TypeAdapter(Choice).validate_python
_FORMS = MappingProxyType({
    "size": (Selection, "条目总数，page 只能为 1"),
    "pages": (Selection, "按序读取，每页最多两条，从第 1 页开始"),
    "stats": (Statistics, "计算全部条目 rows 或非空条目 nonblank 的数量"),
    "list": (Listing, "列出完整合成条目，reverse 为真时按逆序返回"),
})
SUCCESS = frozenset({"ok", "empty", "missing"})


@dataclass(frozen=True)
class View:
    name: str
    shape: Literal["size", "pages", "stats", "list"]

    def __post_init__(self):
        if (type(self.name) is not str or not fullmatch("[a-z][a-z0-9_]{0,31}", self.name)
                or type(self.shape) is not str or self.shape not in _FORMS):
            raise ValueError("invalid document tool")

    def declaration(self):
        model, text = _FORMS[self.shape]
        fields = model.model_json_schema()["properties"]
        fields.pop("view")
        return dict(view=self.name, description=text, parameters=fields,
                    returns="status, values, count, more")


@dataclass(frozen=True)
class Limits:
    work_seconds: float = 120
    tool_seconds: float = 2
    result_bytes: int = 2048
    turns: int = 5
    calls: int = 4
    stalled: int = 2

    def __post_init__(self):
        if (any(type(t) not in (float, int) or not 0 < t <= 3600 or not isfinite(t)
                for t in (self.work_seconds, self.tool_seconds))
                or any(type(n) is not int or not 1 <= n <= cap for n, cap in (
                    (self.result_bytes, 8192), (self.turns, 6), (self.calls, 4), (self.stalled, 4)))):
            raise ValueError("invalid document limits")


@dataclass(frozen=True)
class Directory:
    views: tuple[View, ...] = (View("total", "size"), View("slice", "pages"),
                              View("statistics", "stats"), View("entries", "list"))
    limits: Limits = Limits()

    def __post_init__(self):
        if (type(self.views) is not tuple or not 1 <= len(self.views) <= 8
                or type(self.limits) is not Limits or any(type(v) is not View for v in self.views)
                or len({v.name for v in self.views}) != len(self.views)):
            raise ValueError("invalid document views")

    def register(self, declaration):
        return replace(self, views=self.views + (declaration,))

    def visible(self, shapes):
        return tuple(v for v in self.views if v.shape in shapes)

    def lookup(self, name, shapes):
        return next((v for v in self.visible(shapes) if v.name == name), None)


@dataclass(frozen=True)
class Observation:
    call_id: str
    selection: Choice
    status: str
    values: tuple[str, ...] = ()
    count: int | None = None
    more: bool = False
    work_id: int | None = None

    def progress_key(self):
        # 同一内容的不同别名不推进工作，分页允许相邻页有相同条目。
        return self.status, self.values, self.count, self.more, getattr(self.selection, "page", 1)

    def body(self):
        return dict(status=self.status, values=self.values, count=self.count, more=self.more)


def project(visible, rows, selection, previous, *, token=None):
    # 同一份纯计算也用于提交前及独立事务的结果复核。
    spec = next((v for v in visible if v.name == selection.view), None)
    if spec is None:
        raise ValueError("denied")
    if type(selection) is not _FORMS[spec.shape][0]:
        raise ValueError("invalid_arguments")
    if any(o.selection == selection for o in previous):
        raise ValueError("duplicate")
    if isinstance(selection, Selection):
        page = selection.page
        if spec.shape == "size" and page != 1 or page > 1 and not any(
            o.selection.view == spec.name and isinstance(o.selection, Selection)
            and o.selection.page == page - 1 and o.more for o in previous
        ):
            raise ValueError("invalid_arguments")
    token = token or uuid4().hex
    if rows is None:
        return Observation(token, selection, "missing")
    if spec.shape in ("size", "stats"):
        total = len(rows)
        if isinstance(selection, Statistics) and selection.measure == "nonblank":
            total = sum(bool(row.strip()) for row in rows)
        return Observation(token, selection, "ok", count=total)
    if spec.shape == "list":
        values, more = rows[::-1] if selection.reverse else rows, False
    else:
        values, more = rows[2*(page-1):2*page], len(rows) > 2*page
    return Observation(token, selection, "ok" if values else "empty", values, None, more)


async def _read(views, rows, choice, history, token):
    # 让出执行权以响应取消。实际投影仅处理有界、不可变的合成条目。
    await asyncio.sleep(0)
    return project(views, rows, choice, history, token=token)


@dataclass(frozen=True)
class DocumentTools:
    work_id: int
    directory: Directory
    shapes: tuple[str, ...]
    rows: tuple[str, ...] | None

    def __post_init__(self):
        if (type(self.work_id) is not int or self.work_id <= 0 or type(self.directory) is not Directory
                or type(self.shapes) is not tuple or any(type(s) is not str or s not in _FORMS for s in self.shapes)
                or self.rows is not None and (type(self.rows) is not tuple or len(self.rows) > 16
                    or any(type(r) is not str or len(r) > 256 for r in self.rows))):
            raise ValueError("invalid document binding")

    @property
    def views(self):
        return self.directory.visible(self.shapes)

    async def read(self, work_id, choice, history):
        if (type(history) is not tuple or any(type(row) is not Observation or row.work_id != self.work_id
                                             or row.status not in SUCCESS for row in history)):
            raise PermissionError("foreign document history")
        if type(choice) not in (Selection, Listing, Statistics):
            raise ValueError("invalid document choice")
        result = await self._invoke(work_id, choice, history)
        return replace(result, work_id=self.work_id)

    async def _invoke(self, work_id, choice, history):
        token = uuid4().hex
        if (type(work_id) is not int or work_id != self.work_id
                or not self.directory.lookup(choice.view, self.shapes)):
            raise PermissionError("document access denied")
        limits = self.directory.limits
        loop = asyncio.get_running_loop()
        until = loop.time() + limits.tool_seconds
        try:
            expected = project(self.views, self.rows, choice, history, token=token)
        except ValueError as error:
            return Observation(token, choice, str(error))
        try:
            async with asyncio.timeout_at(until):
                result = await _read(self.views, self.rows, choice, history, token)
            if loop.time() >= until:
                return Observation(token, choice, "timeout")
            if (type(result) is not Observation or result != expected
                    or type(result.count) is not type(expected.count) or type(result.more) is not bool):
                return Observation(token, choice, "invalid_result")
            if len(json.dumps(result.body(), ensure_ascii=False).encode()) > limits.result_bytes:
                return Observation(token, choice, "oversize")
            return result
        except TimeoutError:
            return Observation(token, choice, "timeout")
        except Exception:
            return Observation(token, choice, "failed")
