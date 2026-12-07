"""LLM call recorder wrapper (LLM Recorder)."""

import logging
import time

from ..llm_context import CURRENT_PURPOSE, CURRENT_TASK_ID

logger = logging.getLogger(__name__)


class RecordingProvider:
    def __init__(self, database, provider):
        self.database = database
        self.provider = provider

    @property
    def model(self):
        return getattr(self.provider, "model", "unknown")

    def _record(self, task_id, purpose, status, latency_ms, error=""):
        try:
            with self.database.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO llm_calls (task_id, purpose, model, status, latency_ms, error)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """, (
                        task_id, purpose, self.model, status, latency_ms,
                        (error or "").replace("\x00", "")[:4000],
                    ),
                )
        except Exception:
            logger.exception("failed to record LLM call")

    def complete(self, system_prompt, user_prompt, tools=None):
        task_id = CURRENT_TASK_ID.get()
        purpose = CURRENT_PURPOSE.get() or ""
        started = time.perf_counter()
        try:
            response = self.provider.complete(system_prompt, user_prompt, tools)
        except Exception as exc:
            latency = int((time.perf_counter() - started) * 1000)
            self._record(task_id, purpose, "error", latency, str(exc))
            raise
        latency = int((time.perf_counter() - started) * 1000)
        self._record(task_id, purpose, "success", latency)
        return response

    def chat(self, messages, tools=None):
        task_id = CURRENT_TASK_ID.get()
        purpose = CURRENT_PURPOSE.get() or ""
        started = time.perf_counter()
        try:
            response = self.provider.chat(messages, tools)
        except Exception as exc:
            latency = int((time.perf_counter() - started) * 1000)
            self._record(task_id, purpose, "error", latency, str(exc))
            raise
        latency = int((time.perf_counter() - started) * 1000)
        self._record(task_id, purpose, "success", latency)
        return response

    def __bool__(self):
        return bool(self.provider)
