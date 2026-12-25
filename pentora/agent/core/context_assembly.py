"""统一的预算感知上下文装配：分区、分级压缩、超预算降级。

Planner/Worker 等角色只声明“需要哪些信息分区及压缩变体”，这里统一计算
整个结构化输入的字节预算，并在不足时先压缩低优先级分区、再丢弃可选分区。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ContextSection:
    name: str
    priority: int
    variants: tuple[Any, ...]
    essential: bool = False

    def __post_init__(self):
        if not self.name or not self.variants or type(self.priority) is not int:
            raise ValueError("invalid context section")


@dataclass(frozen=True, slots=True)
class ContextAssembly:
    payload: dict
    stats: dict = field(default_factory=dict)

    def text(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False, separators=(",", ":"))


class ContextBudgetError(Exception):
    """必需上下文在最小形态下仍超出预算；调用方应受控停止本次模型调用。"""


class ContextAssembler:
    """在固定字节预算内装配结构化上下文。"""

    def __init__(self, max_bytes: int):
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("invalid context budget")
        self.max_bytes = max_bytes

    @staticmethod
    def _measure(payload) -> int:
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())

    def build(self, sections, *, meta: dict | None = None, reserve: int = 512) -> ContextAssembly:
        secs = tuple(sections)
        names = [s.name for s in secs]
        if len(names) != len(set(names)):
            raise ValueError("duplicate context section")
        levels = {s.name: 0 for s in secs}
        dropped: set[str] = set()
        base_meta = dict(meta or {})
        budget = self.max_bytes - reserve
        if budget <= 0:
            raise ContextBudgetError("context budget too small")

        def assemble():
            payload = {}
            for s in secs:
                if s.name in dropped:
                    continue
                payload[s.name] = s.variants[min(levels[s.name], len(s.variants) - 1)]
            payload["_context"] = dict(
                base_meta, budget_bytes=budget, assembled_bytes=0, used_bytes=0,
                dropped=sorted(dropped),
                compression={k: levels[k] for k in names
                             if k not in dropped and levels[k] > 0})
            # 统计字段自身也占字节；迭代到固定点，保证 used_bytes 等于实际序列化大小。
            for _ in range(8):
                size = self._measure(payload)
                ctx = payload["_context"]
                if ctx["assembled_bytes"] == size and ctx["used_bytes"] == size:
                    break
                ctx["assembled_bytes"] = size
                ctx["used_bytes"] = size
            return payload

        def variant_bytes(s):
            return self._measure(s.variants[min(levels[s.name], len(s.variants) - 1)])

        payload = assemble()
        if payload["_context"]["used_bytes"] <= budget:
            return ContextAssembly(payload, self._stats(payload, dropped, levels))
        # 优先级数值越小越重要；从最低优先级（数值最大）开始压缩/丢弃。
        tiers = sorted({s.priority for s in secs if not s.essential}, reverse=True)
        for priority in tiers:
            group = sorted((s for s in secs if s.priority == priority and not s.essential),
                           key=variant_bytes, reverse=True)
            # 先逐级压缩本优先级分区，每次只降一级并重新计算预算。
            for s in group:
                while levels[s.name] < len(s.variants) - 1:
                    levels[s.name] += 1
                    payload = assemble()
                    if payload["_context"]["used_bytes"] <= budget:
                        return ContextAssembly(payload, self._stats(payload, dropped, levels))
            # 压缩到底仍放不下，才丢弃本优先级分区（先丢较大的）。
            for s in group:
                dropped.add(s.name)
                payload = assemble()
                if payload["_context"]["used_bytes"] <= budget:
                    return ContextAssembly(payload, self._stats(payload, dropped, levels))
        if payload["_context"]["used_bytes"] > budget:
            raise ContextBudgetError("essential context sections exceed budget")
        return ContextAssembly(payload, self._stats(payload, dropped, levels))

    @staticmethod
    def _stats(payload, dropped, levels):
        return {"budget_bytes": payload["_context"]["budget_bytes"],
                "used_bytes": payload["_context"]["used_bytes"],
                "dropped": sorted(dropped),
                "compression": {k: v for k, v in levels.items() if v > 0 and k not in dropped}}
