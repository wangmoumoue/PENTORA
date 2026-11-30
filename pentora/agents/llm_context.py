"""Context variables for recording LLM calls."""

from contextlib import contextmanager
from contextvars import ContextVar

CURRENT_TASK_ID = ContextVar("llm_task_id", default=None)
CURRENT_PURPOSE = ContextVar("llm_purpose", default="")


@contextmanager
def llm_call(task_id=None, purpose=""):
    task_token = CURRENT_TASK_ID.set(task_id)
    purpose_token = CURRENT_PURPOSE.set(purpose)
    try:
        yield
    finally:
        CURRENT_TASK_ID.reset(task_token)
        CURRENT_PURPOSE.reset(purpose_token)
