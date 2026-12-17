"""Structured application logging.

The text format is kept for interactive use. The JSON format emits one object per
line and always includes task/action/status style fields supplied through
``logger.info(..., extra={...})`` so lifecycle and tool calls can be filtered.
"""

import json
import logging
from datetime import datetime, timezone

LOG_FORMATS = ("text", "json")
TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

_IGNORED_RECORD_FIELDS = {
    "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
    "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
    "pathname", "process", "processName", "relativeCreated", "stack_info",
    "thread", "threadName", "taskName",
}


class TextFormatter(logging.Formatter):
    """Text lines that still carry structured extras as key=value pairs."""

    def format(self, record):
        line = super().format(record)
        extras = []
        for key, value in record.__dict__.items():
            if key in _IGNORED_RECORD_FIELDS or key.startswith("_"):
                continue
            extras.append(f"{key}={value}")
        return f"{line} {' '.join(extras)}" if extras else line


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _IGNORED_RECORD_FIELDS or key.startswith("_"):
                continue
            payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def omit_query(record):
    # Uvicorn 的访问日志第三个参数是含查询字符串的请求路径。
    if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
        record.args = (*record.args[:2], record.args[2].partition("?")[0], *record.args[3:])
    return True


def configure_logging(level, log_format):
    logging.getLogger("uvicorn.access").addFilter(omit_query)
    if log_format not in LOG_FORMATS:
        raise ValueError("log_format must be text or json")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter(TEXT_FORMAT))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    return handler
