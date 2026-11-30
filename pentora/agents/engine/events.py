"""In-process event bus for the Agent Engine."""

import logging

logger = logging.getLogger(__name__)


class AgentEventBus:
    def __init__(self):
        self._subscribers = {}

    def subscribe(self, kind, callback):
        self._subscribers.setdefault(kind, []).append(callback)
        return callback

    def publish(self, kind, payload):
        for callback in self._subscribers.get(kind, ()) + self._subscribers.get("*", ()):
            try:
                callback(kind, payload)
            except Exception:
                logger.exception("agent event subscriber failed", extra={"kind": kind})
