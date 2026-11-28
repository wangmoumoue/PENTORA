"""Persist manually managed tasks and their lifecycle activity."""

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

TRANSITIONS = {
    "start": {"created": "running"},
    "pause": {"running": "paused"},
    "resume": {"paused": "running"},
    "stop": {"created": "stopped", "running": "stopped", "paused": "stopped"},
}


class TaskNotFound(Exception):
    pass


class InvalidTransition(Exception):
    pass


def utc_now():
    return datetime.now(timezone.utc)


class TaskService:
    def __init__(self, database):
        self.database = database

    def create(self, data):
        fields = {}
        for key, limit in (("name", 200), ("description", 4000), ("goal", 4000), ("scope", 4000)):
            value = data.get(key, "" if key == "description" else None)
            if not isinstance(value, str) or len(value.strip()) > limit:
                raise ValueError(f"{key} must be a string of at most {limit} characters")
            fields[key] = value.strip()
            if "\x00" in fields[key]:
                raise ValueError(f"{key} cannot contain a NUL character")
            fields[key].encode("utf-8")
            if key != "description" and not fields[key]:
                raise ValueError(f"{key} is required")

        with self.database.connect() as conn:
            now = utc_now()
            task_id = conn.execute(
                """
                INSERT INTO tasks (name, description, goal, scope, status, created_at, updated_at)
                VALUES (%(name)s, %(description)s, %(goal)s, %(scope)s, 'created', %(now)s, %(now)s)
                RETURNING id
                """,
                {**fields, "now": now},
            ).fetchone()["id"]
            self.record_activity(conn, task_id, "create", None, "created", now)
            task = self.read_task(conn, task_id)
        logger.info("task_id=%s action=create status=created", task_id)
        return task

    def list(self, after_id, limit):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE id > %s ORDER BY id LIMIT %s",
                (after_id, limit),
            )
            return rows.fetchall()

    def get(self, task_id):
        with self.database.connect() as conn:
            return self.read_task(conn, task_id)

    def control(self, task_id, action):
        if not isinstance(action, str) or action not in TRANSITIONS:
            raise ValueError("action must be start, pause, resume or stop")
        with self.database.connect() as conn:
            current = self.read_task(conn, task_id, lock=True)["status"]
            status = TRANSITIONS[action].get(current)
            if status is None:
                raise InvalidTransition(f"cannot {action} a {current} task")
            now = utc_now()
            conn.execute(
                """
                UPDATE tasks SET status = %(status)s, updated_at = %(now)s,
                    first_run_at = CASE WHEN %(action)s = 'start' THEN COALESCE(first_run_at, %(now)s)
                        ELSE first_run_at END,
                    paused_at = CASE WHEN %(status)s = 'paused' THEN %(now)s END,
                    completed_at = CASE WHEN %(status)s = 'stopped' THEN %(now)s ELSE completed_at END
                WHERE id = %(task_id)s
                """,
                {"status": status, "action": action, "now": now, "task_id": task_id},
            )
            self.record_activity(conn, task_id, action, current, status, now)
            task = self.read_task(conn, task_id)
        logger.info("task_id=%s action=%s status=%s", task_id, action, status)
        return task

    def activity(self, task_id, after_id, limit):
        with self.database.connect() as conn:
            self.read_task(conn, task_id)
            rows = conn.execute(
                "SELECT * FROM task_activity WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
                (task_id, after_id, limit),
            )
            return rows.fetchall()

    @staticmethod
    def read_task(conn, task_id, *, lock=False):
        query = "SELECT * FROM tasks WHERE id = %s"
        if lock:
            query += " FOR UPDATE"
        row = conn.execute(query, (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(f"task {task_id} not found")
        return row

    @staticmethod
    def record_activity(conn, task_id, action, previous, status, now):
        conn.execute(
            """
            INSERT INTO task_activity (task_id, action, previous_status, status, created_at)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (task_id, action, previous, status, now),
        )
