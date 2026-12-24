"""只读 MockTool。工具只按页读取已批准的表，不执行过滤、SQL、函数或外部访问。"""

import asyncio
from dataclasses import replace
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .contracts import MaterialObservation, MockData


class ReadRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    table: str
    page: int = Field(ge=1, le=8)


class MockTool:
    """每个工作创建一份；授权范围是当前工作获准的表集合。"""

    def __init__(self, data: MockData, *, work_id: int, tables: frozenset[str], page_size: int = 2):
        if (type(data) is not MockData or type(work_id) is not int or work_id <= 0
                or type(tables) is not frozenset or not tables
                or any(type(t) is not str for t in tables)
                or type(page_size) is not int or not 1 <= page_size <= 8):
            raise ValueError("invalid material tool")
        self.data = data
        self.work_id = work_id
        self.tables = tables
        self.page_size = page_size

    def declarations(self):
        return [dict(table=name, columns=list(self.data.column_names(name)),
                     page_size=self.page_size) for name in sorted(self.tables)]

    async def read(self, request: ReadRequest | dict):
        await asyncio.sleep(0)
        try:
            if isinstance(request, dict):
                request = ReadRequest.model_validate(request)
            table, page = request.table, request.page
        except Exception:
            return MaterialObservation(uuid4().hex, "", self.work_id, "", 1, self.page_size,
                                       "invalid_arguments", (), (), False, 0)
        if table not in self.tables:
            return MaterialObservation(uuid4().hex, "", self.work_id, table, page, self.page_size,
                                       "denied", (), (), False, 0)
        try:
            item = self.data.table(table)
        except KeyError:
            return MaterialObservation(uuid4().hex, "", self.work_id, table, page, self.page_size,
                                       "missing", (), (), False, 0)
        total = len(item.rows)
        if total == 0:
            return MaterialObservation(uuid4().hex, "", self.work_id, table, 1, self.page_size,
                                       "empty", item.columns, (), False, 0)
        pages = (total + self.page_size - 1) // self.page_size
        if page > pages:
            return MaterialObservation(uuid4().hex, "", self.work_id, table, page, self.page_size,
                                       "invalid_arguments", item.columns, (), False, total)
        start = (page - 1) * self.page_size
        rows = item.rows[start:start + self.page_size]
        return MaterialObservation(uuid4().hex, "", self.work_id, table, page, self.page_size,
                                   "ok", item.columns, rows, start + len(rows) < total, total)


def required_tables(spec):
    return frozenset(t for t in (spec.table, spec.left_table, spec.right_table) if t)


def covered(observations, tables, data):
    """判断所有需要的表是否已被成功的分页观察完整读取。"""
    for table in tables:
        rows = data.table(table).rows
        if not rows:
            if not any(o.table == table and o.status == "empty" for o in observations):
                return False
            continue
        pages = {o.page for o in observations if o.table == table and o.status == "ok"}
        if not pages:
            return False
        page_size = max(1, min(8, max(len(o.rows) for o in observations if o.table == table and o.rows)))
        expected = set(range(1, (len(rows) + page_size - 1) // page_size + 1))
        if pages != expected:
            return False
    return True
