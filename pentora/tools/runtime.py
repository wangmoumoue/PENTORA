"""Runtime context available to context-aware tools."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class ToolRuntime:
    database: object
    task_id: int
    exploration_id: int
    company_id: int | None
    actor: str
    intent_id: int | None = None


_CURRENT: ContextVar[ToolRuntime | None] = ContextVar("tool_runtime", default=None)


@contextmanager
def tool_runtime(runtime: ToolRuntime):
    token = _CURRENT.set(runtime)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current_runtime() -> ToolRuntime:
    runtime = _CURRENT.get()
    if runtime is None:
        raise RuntimeError("tool runtime context is not available")
    return runtime
