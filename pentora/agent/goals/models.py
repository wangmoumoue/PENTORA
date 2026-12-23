"""模型只提供交付物候选。运行身份、审核过的文档及批准规则均来自调用方。"""

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict

FieldName = Literal["goal", "description"]
Category = Literal["核对", "计数", "汇总", "其他"]


class GoalError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class DocumentCase:
    """装配方审核的合成原文和别名。禁止从任务请求自动构造发送许可。"""

    goal: str = field(repr=False)
    description: str = field(repr=False)
    # 每项依次为本地别名、范围种类、已批准值。发往模型的只有别名。
    scopes: tuple[tuple[str, str, str], ...] = field(repr=False)
    constraints: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self):
        if (not self.goal.strip() or not self.scopes or type(self.scopes) is not tuple
                or type(self.constraints) is not tuple
                or any(type(row) is not tuple or not all(type(x) is str and x.strip() for x in row)
                       for row in self.scopes + self.constraints)
                or any(len(row) != 3 for row in self.scopes)
                or any(len(row) != 2 for row in self.constraints)
                or len({alias for alias, _, _ in self.scopes}) != len(self.scopes)
                or any(kind not in ("allow", "deny") for kind, _ in self.constraints)
                or len({text for _, text in self.constraints}) != len(self.constraints)):
            raise GoalError("invalid_case")

    def check(self, task, config):
        if (task.goal, task.description) != (self.goal, self.description):
            raise GoalError("input_review")
        if any((kind, value) not in config.scope for _, kind, value in self.scopes):
            raise GoalError("scope_review")
        if config.constraints != self.constraints:
            raise GoalError("constraint_review")
        # 描述中的每一行均须有已审核的用途，未登记的新限制不能被模型遗漏。
        permitted = {alias for alias, _, _ in self.scopes}
        for kind, text in self.constraints:
            if ((kind == "allow" and text.startswith(("禁止", "不得", "不许")))
                    or (kind == "deny" and text.startswith("允许"))):
                raise GoalError("constraint_review")
            if self.rule_source(text) == "description":
                permitted.add(text)
        if (set(self.description.splitlines()) != permitted
                or re.search(r"禁止|不得|不许|仅限|允许|忽略.*指令|扩大范围|批准范围", self.deliverables)):
            raise GoalError("constraint_review")

    def rule_source(self, text):
        return "goal" if text in re.split(r"[；;。，,\n]", self.goal) else "description"

    @property
    def deliverables(self):
        goal = self.goal
        for _, rule in self.constraints:
            if self.rule_source(rule) == "goal":
                goal = goal.replace(rule, "；")
        return goal


class GoalDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str
    category: Category
    vulnclass: str
    source_field: FieldName
    source_quote: str
    scope_refs: list[str]


class ConstraintDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["allow", "deny"]
    source_field: FieldName
    source_quote: str
    matched_ref: str


class ScopeMention(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_field: FieldName
    source_quote: str
    matched_ref: str


class GoalBatchDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    goals: list[GoalDraft]
    constraints: list[ConstraintDraft]
    scope_mentions: list[ScopeMention]
    needs_review: bool
    review_codes: list[str]


@dataclass(frozen=True, slots=True)
class GoalRef:
    task_id: int
    run_id: int
    exploration_id: int
    node_id: int
    ordinal: int
    text: str = field(repr=False)
    category: Category
    vulnclass: str
    content_version: int


def _check_coverage(goal, result):
    # 合成文档只允许忽略明确的过程子句。遗漏交付物、合并独立子句或分类矛盾都转人工。
    remaining = goal
    for item in result:
        text = item["text"]
        if any(mark in text for mark in ("；", ";", "。", "\n")) or text.startswith(("读取", "整理")):
            raise GoalError("review_required")
        for prefix, expected in (("核对", "核对"), ("统计", "计数"), ("汇总", "汇总")):
            if text.startswith(prefix) and item["category"] != expected:
                raise GoalError("category_review")
        remaining = remaining.replace(text, "；", 1)
    for part in re.split(r"[；;。，,\n]", remaining):
        clause = part.strip()
        if clause and clause not in ("并", "并且", "然后", "再", "以及") and not re.fullmatch(
                r"(?:先|再)?(?:读取|整理)(?:合成)?文档[A-Z0-9]+", clause):
            raise GoalError("coverage_review")


def validate_candidates(parsed, case):
    """仅允许摘录已审核的交付物，拒绝部分成功与模型自报的授权。"""
    if parsed["needs_review"] or parsed["review_codes"]:
        raise GoalError("review_required")
    rules = [(f"C{i}", kind, text, case.rule_source(text)) for i, (kind, text) in enumerate(case.constraints, 1)]
    mentions = [(f"S{i}", alias) for i, (alias, _, _) in enumerate(case.scopes, 1)]
    if sorted((x["matched_ref"], x["kind"], x["source_quote"], x["source_field"])
              for x in parsed["constraints"]) != sorted(rules):
        raise GoalError("constraint_review")
    if (any(x["source_field"] != "description" for x in parsed["scope_mentions"])
            or sorted((x["matched_ref"], x["source_quote"])
                      for x in parsed["scope_mentions"]) != sorted(mentions)):
        raise GoalError("scope_review")
    if not 1 <= len(parsed["goals"]) <= 8:
        raise GoalError("invalid_goals")
    result, seen, cursor = [], set(), 0
    for item in parsed["goals"]:
        text = item["text"].strip()
        key = "".join(text.split()).casefold()
        refs = item["scope_refs"]
        pos = case.deliverables.find(text, cursor)
        if (not 1 <= len(text) <= 512 or key in seen or item["source_field"] != "goal"
                or text != item["source_quote"] or pos < 0 or item["vulnclass"]
                or not refs or len(set(refs)) != len(refs)
                or not set(refs) <= {ref for ref, _ in mentions}):
            raise GoalError("invalid_goal")
        seen.add(key)
        cursor = pos + len(text)
        result.append({"text": text, "category": item["category"], "vulnclass": item["vulnclass"]})
    _check_coverage(case.deliverables, result)
    return tuple(result)
