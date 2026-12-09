"""Task record exposed by the manual API."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, field_validator


class TaskRecord(BaseModel):
    """Public fields from the ARTEX database Task object."""

    id: int
    name: str
    category_id: int | None
    category_name: str | None
    pinned: bool
    pinned_at: datetime | None
    description: str
    goal: str
    exploration_id: int
    status: Literal["created", "running", "paused", "done", "failed", "timeout"]
    paused: bool
    queued: bool
    queued_at: datetime | None
    queue_mode: str | None
    llm_profile_id: int | None
    llm_profile_ids: list[int] | None
    active_llm_profile_id: int | None
    llm_failover_state: Literal["default", "ready", "chain_exhausted"]
    llm_failover_reason: str | None
    llm_rotate: bool
    source_task_ids: list[int] | None
    company_ids: list[int] | None
    parent_ref: str | None
    created_at: datetime
    completed_at: datetime | None
    timeout_seconds: int
    first_run_at: datetime | None
    deadline_at: datetime | None
    plan_heartbeat_seconds: int
    plan_quiet_mode: bool
    target_gate: bool
    coverage_enabled: bool

    @field_validator(
        "category_name", "queue_mode", "parent_ref", "source_task_ids", "company_ids",
        "llm_profile_ids", "llm_failover_reason",
    )
    @classmethod
    def omit_empty_optional_fields(cls, value):
        return value or None


def rfc3339(value, *, fractional=False):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local = value.astimezone()
    result = local.strftime("%Y-%m-%dT%H:%M:%S")
    if fractional and local.microsecond:
        result += f".{local.microsecond:06d}".rstrip("0")
    offset = local.strftime("%z")
    return result + ("Z" if offset == "+0000" else f"{offset[:3]}:{offset[3:5]}")


def _unix(value):
    return int(value.timestamp()) if value is not None else 0


def empty_metrics():
    return {
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
        "last_activity_unix": 0, "goals_total": 0, "goals_met": 0, "in_flight": 0,
        "findings": {"critical": 0, "high": 0, "medium": 0, "low": 0},
    }


def task_dto(task, metrics=None, planning=None):
    """Build the ARTEX HTTP TaskDTO returned by the task list/detail/create APIs."""
    metrics = metrics or empty_metrics()
    status = task["status"]
    if status not in ("done", "failed", "timeout"):
        if task["queued"]:
            status = "queued"
        elif task["paused"]:
            status = "paused"
    source_ids = task["source_task_ids"] or []
    dto = {
        "id": str(task["id"]),
        "exploration_id": task["exploration_id"],
        "name": task["name"],
        "pinned": bool(task["pinned"]),
        "description": task["description"],
        "goal": task["goal"],
        "status": status,
        "created_at": rfc3339(task["created_at"]),
        "created_unix": _unix(task["created_at"]),
        "completed_at": rfc3339(task["completed_at"]),
        "completed_unix": _unix(task["completed_at"]),
        "last_activity_unix": metrics["last_activity_unix"],
        "paused": bool(task["paused"]),
        "queued": bool(task["queued"]),
        "tokens": {
            "input_tokens": metrics["input_tokens"],
            "output_tokens": metrics["output_tokens"],
            "cache_read_tokens": metrics["cache_read_tokens"],
            "cache_write_tokens": metrics["cache_write_tokens"],
        },
        "goals_total": metrics["goals_total"],
        "goals_met": metrics["goals_met"],
        "in_flight": metrics["in_flight"],
        "findings": metrics.get("findings") or {
            "critical": metrics.get("critical", 0),
            "high": metrics.get("high", 0),
            "medium": metrics.get("medium", 0),
            "low": metrics.get("low", 0),
        },
        "llm_profile_ids": [int(value) for value in (task["llm_profile_ids"] or [])],
        "llm_rotate": bool(task["llm_rotate"]),
        "llm_failover_state": task["llm_failover_state"] or "default",
        "source_task_ids": [str(value) for value in source_ids],
        "company_ids": task["company_ids"] or None,
        "coverage_enabled": bool(task["coverage_enabled"]),
        "plan_quiet_mode": bool(task["plan_quiet_mode"]),
        "target_gate": bool(task["target_gate"]),
    }
    if task.get("archive_blocked_by_task_id") is not None:
        dto["archive_blocked_by_task_id"] = task["archive_blocked_by_task_id"]
    if task["category_id"] is not None:
        dto["category_id"] = task["category_id"]
    if task["category_name"]:
        dto["category_name"] = task["category_name"]
    if task["pinned_at"] is not None:
        dto["pinned_at"] = rfc3339(task["pinned_at"])
    if task["llm_profile_id"] is not None:
        dto["llm_profile_id"] = task["llm_profile_id"]
    if task["active_llm_profile_id"] is not None:
        dto["active_llm_profile_id"] = task["active_llm_profile_id"]
    if task["llm_failover_reason"]:
        dto["llm_failover_reason"] = task["llm_failover_reason"]
    if planning is not None:
        dto["planning"] = planning
    return dto
