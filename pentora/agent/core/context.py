"""生成本轮只读上下文。裁剪和固定样本摘要均不改变记录。"""

from collections.abc import Callable
from dataclasses import dataclass

from pentora.llm import Message
from .memory import history
from .models import ContextStats, ContextView, CoreError, SessionScope, TurnRecord


def byte_size(messages):
    return sum(len(m.content.encode()) for m in messages)


@dataclass(frozen=True, slots=True)
class Budget:
    limit: int
    unit: str = "bytes"
    measure: Callable = byte_size

    def count(self, messages):
        if type(self.limit) is not int or self.limit <= 0:
            raise CoreError("capacity_error")
        try:
            n = self.measure(messages)
            if type(n) is int and n >= 0:
                return n
        except Exception:
            pass
        raise CoreError("capacity_error")


def token_budget(window, output, overhead, margin, cap, counter):
    # 仅用于验证可替换性，实际模型窗口和分词器由未来装配方提供。
    if (not callable(counter) or any(type(n) is not int or n < 0
                                    for n in (window, output, overhead, margin, cap))
            or not output or not cap or window <= output + overhead + margin):
        raise CoreError("capacity_error")
    return Budget(min(cap, window - output - overhead - margin), "tokens", counter)


@dataclass(frozen=True, slots=True)
class ContextPolicy:
    mode: str = "trim"
    keep_recent_turns: int = 1
    max_input_bytes: int = 65536
    summary_max_bytes: int = 1024

    def __post_init__(self):
        if self.mode not in ("trim", "mock_summary") or not self.max_input_bytes or any(
                type(n) is not int or n < 0 for n in
                (self.keep_recent_turns, self.max_input_bytes, self.summary_max_bytes)):
            raise CoreError("capacity_error")


@dataclass(frozen=True, slots=True)
class Summary:
    scope: SessionScope
    revision: int
    sequences: tuple[int, ...]
    text: str
    source: str = "mock"


class SummaryUnavailable(Exception):
    """合成剧本显式注入的可降级错误。"""


def mock_summary(scope, revision, prefix, limit):
    # 固定样本严格匹配原始消息对，不接受任意摘要指令。
    expected = (Message("user", "sample-a|mock|present=true|length=3"),
                Message("assistant", '{"title_present":true}'))
    if history(prefix) == expected:
        return Summary(scope, revision, tuple(r.sequence for r in prefix),
                       "[mock unverified] sample-a:title")
    return None


def compact_context(scope, revision, prefix, policy, available):
    if policy.mode == "trim":
        return (), None
    limit = min(policy.summary_max_bytes, available)
    if limit <= 0:
        return (), "no_space"
    try:
        item = mock_summary(scope, revision, prefix, limit)
    except SummaryUnavailable:
        return (), "summary_unavailable"
    except Exception:
        raise CoreError("summary_error") from None
    if item is None:
        return (), "sample_missing"
    if (not isinstance(item, Summary) or item.source != "mock" or item.scope != scope
            or item.revision != revision or item.sequences != tuple(r.sequence for r in prefix)):
        raise CoreError("context_invalid")
    if (not isinstance(item.text, str) or not item.text.startswith("[mock unverified] ")
            or not item.text.removeprefix("[mock unverified] ").strip() or len(item.text.encode()) > limit):
        return (), "invalid_summary"
    return (Message("user", item.text),), None


def build_context(scope, records: tuple[TurnRecord, ...], system, current,
                  policy=ContextPolicy(), budget=None):
    if system.role not in ("system", "developer") or current.role != "user":
        raise CoreError("context_invalid")
    budget = budget or Budget(policy.max_input_bytes)
    rows = tuple(r for r in records if r.outcome == "success")
    if any(r.sequence != i for i, r in enumerate(records, 1)):
        raise CoreError("context_invalid")

    def assemble(start, summary=()):
        return (system,) + summary + history(rows[start:]) + (current,)

    full = assemble(0)
    start, summary, reason, mode = 0, (), None, "full"
    if budget.count(full) > budget.limit:
        start = max(0, len(rows) - policy.keep_recent_turns)
        if budget.count(assemble(start)) > budget.limit:
            raise CoreError("context_too_large")
        while start and budget.count(assemble(start - 1)) <= budget.limit:
            start -= 1
        remaining = policy.summary_max_bytes
        if budget.unit == "bytes":
            remaining = budget.limit - budget.count(assemble(start))
        summary, reason = compact_context(scope, len(records), rows[:start], policy, remaining)
        if summary and budget.count(assemble(start, summary)) > budget.limit:
            summary, reason = (), "no_space"
        mode = "mock_summary" if summary else "trim"

    messages = assemble(start, summary)
    measured = budget.count(messages)
    if measured > budget.limit:
        raise CoreError("context_invalid")
    omitted = tuple(r.sequence for r in rows[:start])
    return ContextView(messages, ContextStats(
        mode, budget.unit, budget.limit, measured, byte_size(full), byte_size(messages),
        byte_size(summary), tuple(r.sequence for r in rows[start:]), omitted,
        omitted if summary else (), reason))
