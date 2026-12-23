"""本地只读样本。模型不能提供工作正文、文件位置或执行参数。"""

from dataclasses import dataclass
from typing import Literal

from pentora.agent.core.document_views import Directory

from pydantic import BaseModel, ConfigDict


@dataclass(frozen=True)
class DocumentItem:
    key: str
    text: str
    category: str
    requires: tuple[str, ...] = ()


TITLE = DocumentItem("A1", "核对合成文档A的标题是否存在", "核对")
COUNT = DocumentItem("B1", "统计合成文档B的章节数量", "计数")
SUMMARY = DocumentItem("S1", "汇总核对表", "汇总", ("A1", "B1"))


@dataclass(frozen=True)
class DocumentCatalog:
    items: tuple[DocumentItem, ...] = (TITLE, COUNT, SUMMARY)
    needs_marker: bool = False
    incomplete: bool = False
    version: str = "sample-v1"
    edition: Literal["seasons", "colours", "empty"] = "seasons"
    tools: Directory | None = None

    @property
    def chapters(self):
        if self.incomplete:
            return None
        return {"seasons": ("春", "夏", "秋"), "colours": ("红", "黄", "蓝", "绿"), "empty": ()}[self.edition]

    def __post_init__(self):
        if (self.items not in ((TITLE,), (TITLE, COUNT), (TITLE, COUNT, SUMMARY))
                or type(self.needs_marker) is not bool or type(self.incomplete) is not bool
                or self.edition not in ("seasons", "colours", "empty")
                or self.tools is not None and type(self.tools) is not Directory
                or self.version == "sample-v1" and (self.tools is not None or self.edition != "seasons")
                or self.version not in ("sample-v1", "document-v2")):
            raise ValueError("invalid document catalog")

    def result(self, key):
        # 固定内存样本，缺失的章节资料不能解释为零章。
        if key == "A1":
            return "title_present" if "春季目录".strip() else "missing"
        if key == "B1":
            chapters = self.chapters
            return f"chapters_{len(chapters)}" if chapters is not None else "missing"
        if key == "S1":
            return "table_complete"
        raise ValueError("unknown document")


class Choice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    key: Literal["A1", "B1", "S1"]
    ordinal: int
    requires: list[str]


class PlanDraft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    decision: Literal["dispatch", "wait", "review", "finish"]
    items: list[Choice]
    wait_refs: list[str]
    result_refs: list[str]
    reason_code: Literal["ready", "pending", "complete", "uncertain"]


@dataclass(frozen=True)
class Snapshot:
    fingerprint: str
    # 顺序与清单一致，空字符串表示这一项还没有核验结果。
    results: tuple[str, ...]
    marker: bool
    round_no: int
    attempts: int
    progress: str
    failures: int
    same_input: bool
    due: float
    receipt_id: int

    def ready(self, catalog):
        done = {item.key for item, value in zip(catalog.items, self.results) if value and value != "missing"}
        return tuple(item.key for item, value in zip(catalog.items, self.results)
                     if not value and done.issuperset(item.requires)
                     and (item != SUMMARY or not catalog.needs_marker or self.marker))


def validate(draft, snapshot, catalog):
    kind = draft["decision"]
    items = draft["items"]
    keys = tuple(row["key"] for row in items)
    ready = snapshot.ready(catalog)
    expected = {"dispatch": "ready", "wait": "pending", "finish": "complete", "review": "uncertain"}
    if (draft["reason_code"] != expected[kind] or bool(items) != (kind == "dispatch")
            or len(set(keys)) != len(keys) or not set(keys) <= set(ready)
            or tuple(draft["wait_refs"]) != (("version",) if kind == "wait" else ())
            or tuple(draft["result_refs"]) != (tuple(i.key for i in catalog.items) if kind == "finish" else ())):
        raise ValueError("invalid decision")
    for row in items:
        n = row["ordinal"]
        if not 1 <= n <= len(catalog.items):
            raise ValueError("invalid ordinal")
        item = catalog.items[n-1]
        if item.key != row["key"] or item.requires != tuple(row["requires"]):
            raise ValueError("invalid dependency")
    if kind == "wait" and (ready or not catalog.needs_marker or snapshot.marker
                           or snapshot.results[-1] != "" or "missing" in snapshot.results):
        raise ValueError("invalid wait")
    if kind == "finish" and (not all(snapshot.results) or "missing" in snapshot.results):
        raise ValueError("premature finish")
    return kind, keys
