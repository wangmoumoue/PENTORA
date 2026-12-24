"""Worker 受控工具注册与调用审计。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4


@dataclass(frozen=True)
class ToolCallResult:
    call_id: str
    name: str
    status: str
    output: object = None
    error: str = ""


class ToolRegistry:
    """按名称注册只读工具，并记录调用摘要；不作为权限授予机制。"""

    def __init__(self, repository):
        self.repository = repository
        self._handlers = {}
        self._read_only = {}

    def register(self, name: str, handler, *, read_only: bool = True):
        if not isinstance(name, str) or not name.strip() or not callable(handler):
            raise ValueError("invalid tool")
        self._handlers[name] = handler
        self._read_only[name] = bool(read_only)

    def call(self, name: str, request: str, item) -> ToolCallResult:
        intent_id = getattr(item, "intent_id", item)
        call_id = uuid4().hex
        handler = self._handlers.get(name)
        if handler is None:
            result = ToolCallResult(call_id, name, "denied", error="unknown_tool")
        else:
            try:
                output = handler(request, item)
                result = ToolCallResult(call_id, name, "success", output=output)
            except Exception:
                result = ToolCallResult(call_id, name, "error", error="tool_failed")
        self.repository.record_tool_call(intent_id, result)
        return result
