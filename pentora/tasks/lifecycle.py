"""State transitions shared by manual commands and execution feedback."""

from datetime import datetime, timedelta, timezone

from .models import Task, TaskStatus as S


class TaskNotFound(Exception):
    pass


class Conflict(Exception):
    pass


class UnauthorizedScope(Exception):
    pass


class InvalidConfiguration(Exception):
    pass


class ExecutionError(Exception):
    pass


ACTIVE = {S.RUNNING, S.PAUSED}
FINAL = {S.COMPLETED, S.FAILED, S.TIMEOUT, S.STOPPED}
ALLOWED = {
    "start": {S.CREATED},
    "pause": {S.RUNNING},
    "resume": {S.PAUSED, S.INTERRUPTED},
    "stop": ACTIVE | {S.INTERRUPTED},
    "interrupt": ACTIVE,
}


def now():
    return datetime.now(timezone.utc)


def check(task, action):
    if task.status not in ALLOWED[action]:
        raise Conflict(f"cannot {action} a {task.status} task")


def remaining(task: Task, at):
    if task.timeout_seconds == 0:
        return None
    if task.deadline_at is None:
        return float(task.timeout_seconds)
    return max(0.0, (task.deadline_at - (task.paused_at or at)).total_seconds())


def transition(task: Task, status: S, reason="", *, at=None):
    at = at or now()
    if status == S.RUNNING:
        budget = remaining(task, at)
        task.first_run_at = task.first_run_at or at
        task.deadline_at = None if budget is None else at + timedelta(seconds=budget)
    if status in (S.INTERRUPTED, S.PAUSED):
        task.paused_at = task.paused_at or at
    else:
        task.paused_at = None
    task.paused = status in (S.PAUSED, S.INTERRUPTED)
    task.completed_at = at if status in FINAL else None
    task.status = status
    task.end_reason = reason
