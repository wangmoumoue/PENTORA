"""In-process event inbox used by the per-task resident runtime."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TaskEvent:
    kind: str
    payload: dict = field(default_factory=dict)


class TaskInbox:
    """A small blocking queue with event coalescing (debounce)."""

    def __init__(self):
        self._events = deque()
        self._condition = threading.Condition()
        self._closed = False

    def publish(self, kind, payload=None):
        with self._condition:
            if self._closed:
                return
            self._events.append(TaskEvent(kind, payload or {}))
            self._condition.notify_all()

    def wait(self, timeout=None, debounce=0.0):
        """Return the next event batch.

        The first event is waited for up to ``timeout`` seconds.  Once one
        arrives, ``debounce`` seconds are used to collect the burst that follows
        (worker completions, findings, asset discoveries) into one planning
        wake-up.  A timeout with no event returns an empty list.
        """
        with self._condition:
            if not self._events and not self._closed:
                self._condition.wait(timeout)
            if not self._events:
                return []
            batch = list(self._events)
            self._events.clear()

        if debounce <= 0:
            return batch

        deadline = time.monotonic() + debounce
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with self._condition:
                if not self._events and not self._closed:
                    self._condition.wait(remaining)
                more = list(self._events)
                self._events.clear()
            if not more:
                break
            batch.extend(more)
        return batch

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    @property
    def closed(self):
        with self._condition:
            return self._closed
