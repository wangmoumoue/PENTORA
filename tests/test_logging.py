import json
import logging

from pentora.server.logging import JsonFormatter, TextFormatter


def test_json_log_formatter_exposes_structured_fields():
    record = logging.LogRecord(
        "pentora.tasks.service", logging.INFO, __file__, 1, "task lifecycle", (), None,
    )
    record.task_id = 42
    record.action = "start"
    record.status = "running"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "task lifecycle"
    assert payload["task_id"] == 42
    assert payload["action"] == "start"
    assert payload["status"] == "running"
    assert payload["level"] == "INFO"

def test_text_log_formatter_keeps_structured_fields():
    record = logging.LogRecord(
        "pentora.tasks.service", logging.INFO, __file__, 1, "task lifecycle", (), None,
    )
    record.task_id = 7
    record.action = "pause"
    record.status = "paused"
    line = TextFormatter("%(levelname)s %(message)s").format(record)
    assert "task lifecycle" in line
    assert "task_id=7" in line
    assert "action=pause" in line
    assert "status=paused" in line
