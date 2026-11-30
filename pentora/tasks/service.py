"""Persist manually managed tasks, environments and lifecycle activity."""

import json
import logging
from datetime import datetime, timezone

from psycopg import sql
from psycopg.types.json import Jsonb

from ..graphs.asset.scope import ScopeStore

logger = logging.getLogger(__name__)

TRANSITIONS = {
    "start": {"created": "running"},
    "pause": {"running": "paused"},
    "resume": {"paused": "running"},
    "stop": {"created": "stopped", "running": "stopped", "paused": "stopped"},
}
DEFAULT_ENVIRONMENT = "lab"
MAX_CONFIG_BYTES = 65536


class TaskNotFound(Exception):
    pass


class InvalidTransition(Exception):
    pass


def utc_now():
    return datetime.now(timezone.utc)


def validate_environment(environment, config):
    if not isinstance(environment, str):
        raise ValueError("environment must be a string")
    environment = environment.strip()
    if not environment or len(environment) > 100 or "\x00" in environment:
        raise ValueError("environment must be 1-100 characters without NUL")
    environment.encode("utf-8")
    if not isinstance(config, dict):
        raise ValueError("environment_config must be a JSON object")
    try:
        encoded = json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("environment_config must be JSON serializable") from exc
    if len(encoded) > MAX_CONFIG_BYTES:
        raise ValueError(f"environment_config exceeds {MAX_CONFIG_BYTES} bytes")
    return environment, config


class TaskService:
    def __init__(self, database):
        self.database = database

    def create(self, data):
        fields = {}
        for key, limit in (("name", 200), ("description", 4000), ("goal", 4000), ("scope", 4000)):
            value = data.get(key, "" if key in ("description", "name") else None)
            if not isinstance(value, str) or len(value.strip()) > limit:
                raise ValueError(f"{key} must be a string of at most {limit} characters")
            fields[key] = value.strip()
            if "\x00" in fields[key]:
                raise ValueError(f"{key} cannot contain a NUL character")
            fields[key].encode("utf-8")
            if key in ("goal", "scope") and not fields[key]:
                raise ValueError(f"{key} is required")
        environment, config = validate_environment(
            data.get("environment", DEFAULT_ENVIRONMENT), data.get("environment_config", {})
        )
        category_id = data.get("category_id")
        company_id = data.get("company_id")
        timeout_seconds = data.get("timeout_seconds", 0)
        plan_heartbeat_seconds = max(600, int(data.get("plan_heartbeat_seconds", 300)))
        plan_quiet_mode = bool(data.get("plan_quiet_mode", True))
        coverage_enabled = bool(data.get("coverage_enabled", True))
        target_gate = bool(data.get("target_gate", False))
        parent_ref = data.get("parent_ref")

        with self.database.connect() as conn:
            if category_id is not None and conn.execute(
                "SELECT 1 FROM task_categories WHERE id = %s", (category_id,),
            ).fetchone() is None:
                raise ValueError("task category not found")
            if company_id is not None and conn.execute(
                "SELECT 1 FROM companies WHERE id = %s", (company_id,),
            ).fetchone() is None:
                raise ValueError("company not found")
            now = utc_now()
            exploration_id = conn.execute(
                """
                INSERT INTO explorations (description, goal, created_at, updated_at)
                VALUES (%(description)s, %(goal)s, %(now)s, %(now)s)
                RETURNING id
                """,
                {"description": fields["description"], "goal": fields["goal"], "now": now},
            ).fetchone()["id"]
            origin = {
                "summary": f"Task origin: {fields['description']}; Goal: {fields['goal']}",
                "description": fields["description"],
                "goal": fields["goal"],
            }
            conn.execute(
                """
                INSERT INTO exploration_nodes (
                    exploration_id, kind, payload, priority, state, origin
                ) VALUES (%s, 'fact', %s, 0, 'origin', 'system')
                """, (exploration_id, Jsonb(origin)),
            )
            task_id = conn.execute(
                """
                INSERT INTO tasks (
                    name, description, goal, scope, status, exploration_id,
                    category_id, company_id, timeout_seconds, plan_heartbeat_seconds,
                    plan_quiet_mode, coverage_enabled, target_gate, parent_ref,
                    created_at, updated_at
                ) VALUES (
                    %(name)s, %(description)s, %(goal)s, %(scope)s, 'created',
                    %(exploration_id)s, %(category_id)s, %(company_id)s,
                    %(timeout_seconds)s, %(plan_heartbeat_seconds)s,
                    %(plan_quiet_mode)s, %(coverage_enabled)s, %(target_gate)s,
                    %(parent_ref)s, %(now)s, %(now)s
                )
                RETURNING id
                """,
                {
                    **fields,
                    "now": now,
                    "exploration_id": exploration_id,
                    "category_id": category_id,
                    "company_id": company_id,
                    "timeout_seconds": timeout_seconds,
                    "plan_heartbeat_seconds": plan_heartbeat_seconds,
                    "plan_quiet_mode": plan_quiet_mode,
                    "coverage_enabled": coverage_enabled,
                    "target_gate": target_gate,
                    "parent_ref": parent_ref,
                },
            ).fetchone()["id"]
            conn.execute(
                """
                UPDATE task_environments SET environment = %s, config = %s WHERE task_id = %s
                """, (environment, Jsonb(config), task_id),
            )
            self.record_activity(conn, task_id, "create", None, "created", now)
            task = self.read_task(conn, task_id)
        logger.info(
            "task lifecycle", extra={"task_id": task_id, "action": "create", "status": "created"},
        )
        return task

    def list(self, after_id, limit):
        with self.database.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*, e.environment, e.config AS environment_config
                FROM tasks t LEFT JOIN task_environments e ON e.task_id = t.id
                WHERE t.id > %s ORDER BY t.id LIMIT %s
                """, (after_id, limit),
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
                    paused = (%(status)s = 'paused'),
                    paused_at = CASE WHEN %(status)s = 'paused' THEN %(now)s END,
                    deadline_at = CASE
                        WHEN %(action)s = 'start' AND deadline_at IS NULL AND timeout_seconds > 0
                            THEN %(now)s + make_interval(secs => timeout_seconds)
                        WHEN %(action)s = 'resume' AND deadline_at IS NOT NULL AND paused_at IS NOT NULL
                            THEN deadline_at + (%(now)s - paused_at)
                        ELSE deadline_at END,
                    completed_at = CASE WHEN %(status)s = 'stopped' THEN %(now)s ELSE completed_at END
                WHERE id = %(task_id)s
                """,
                {"status": status, "action": action, "now": now, "task_id": task_id},
            )
            self.record_activity(conn, task_id, action, current, status, now)
            task = self.read_task(conn, task_id)
        logger.info(
            "task lifecycle",
            extra={"task_id": task_id, "action": action, "status": status},
        )
        return task

    def activity(self, task_id, after_id, limit):
        with self.database.connect() as conn:
            self.read_task(conn, task_id)
            rows = conn.execute(
                "SELECT * FROM task_activity WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
                (task_id, after_id, limit),
            )
            return rows.fetchall()

    def update(self, task_id, data):
        allowed = {"name", "category_id", "pinned", "plan_quiet_mode", "target_gate"}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"unsupported task fields: {', '.join(sorted(unknown))}")
        if "name" in data:
            name = data["name"]
            if not isinstance(name, str) or len(name.strip()) > 200 or "\x00" in name:
                raise ValueError("name must be a string of at most 200 characters")
            name.encode("utf-8")
            data["name"] = name.strip()
        with self.database.connect() as conn:
            self.read_task(conn, task_id, lock=True)
            if "category_id" in data and data["category_id"] is not None:
                if conn.execute(
                    "SELECT 1 FROM task_categories WHERE id = %s", (data["category_id"],),
                ).fetchone() is None:
                    raise ValueError("task category not found")
            assignments = []
            values = []
            for column in ("name", "category_id", "plan_quiet_mode", "target_gate"):
                if column in data:
                    assignments.append(sql.SQL("{} = %s").format(sql.Identifier(column)))
                    values.append(data[column])
            if "pinned" in data:
                assignments.append(sql.SQL("pinned_at = CASE WHEN %s THEN now() ELSE NULL END"))
                values.append(data["pinned"])
            if assignments:
                conn.execute(
                    sql.SQL("UPDATE tasks SET {}, updated_at = now() WHERE id = %s").format(
                        sql.SQL(", ").join(assignments),
                    ), [*values, task_id],
                )
            return self.read_task(conn, task_id)

    def delete(self, task_id):
        with self.database.connect() as conn:
            task = self.read_task(conn, task_id, lock=True)
            conn.execute("DELETE FROM task_activity WHERE task_id = %s", (task_id,))
            conn.execute("DELETE FROM tasks WHERE id = %s", (task_id,))
            conn.execute("DELETE FROM explorations WHERE id = %s", (task["exploration_id"],))
        logger.info(
            "task deleted", extra={"task_id": task_id, "action": "delete"},
        )

    def get_environment(self, task_id):
        with self.database.connect() as conn:
            self.read_task(conn, task_id)
            return self.read_environment(conn, task_id)

    def update_environment(self, task_id, environment, config):
        environment, config = validate_environment(environment, config)
        with self.database.connect() as conn:
            self.read_task(conn, task_id, lock=True)
            row = conn.execute(
                """
                UPDATE task_environments SET environment = %s, config = %s
                WHERE task_id = %s
                RETURNING task_id, environment, config, created_at, updated_at
                """, (environment, Jsonb(config), task_id),
            ).fetchone()
        logger.info(
            "task environment updated",
            extra={"task_id": task_id, "action": "update_environment", "environment": environment},
        )
        return row

    def context(self, task_id):
        """One request with the task, environment, scope, constraints and status."""
        with self.database.connect() as conn:
            task = self.read_task(conn, task_id)
            scope = conn.execute(
                "SELECT * FROM task_scope WHERE task_id = %s ORDER BY id", (task_id,),
            ).fetchall()
            company_scope = []
            if task["company_id"] is not None:
                company_scope = conn.execute(
                    "SELECT * FROM company_scope WHERE company_id = %s ORDER BY id",
                    (task["company_id"],),
                ).fetchall()
            constraints = conn.execute(
                "SELECT * FROM task_constraints WHERE exploration_id = %s ORDER BY id",
                (task["exploration_id"],),
            ).fetchall()
            exploration = conn.execute(
                "SELECT * FROM explorations WHERE id = %s", (task["exploration_id"],),
            ).fetchone()
            counts = {
                row["type"]: row["count"] for row in conn.execute(
                    """
                    SELECT a.type, count(*) AS count FROM task_asset_links l
                    JOIN assets a ON a.id = l.asset_id
                    WHERE l.task_id = %s GROUP BY a.type ORDER BY a.type
                    """, (task_id,),
                )
            }
            assets = sum(counts.values())
        presented_scope = [ScopeStore.present(dict(row)) for row in scope]
        presented_company_scope = [ScopeStore.present(dict(row)) for row in company_scope]
        return {
            "task": task,
            "environment": {
                "environment": task["environment"],
                "config": task["environment_config"],
            },
            "scope": presented_scope,
            "company_scope": presented_company_scope,
            "constraints": constraints,
            "exploration": exploration,
            "assets": {"total": assets, "by_type": counts},
        }

    @staticmethod
    def read_environment(conn, task_id):
        return conn.execute(
            """
            SELECT task_id, environment, config, created_at, updated_at
            FROM task_environments WHERE task_id = %s
            """, (task_id,),
        ).fetchone()

    @staticmethod
    def read_task(conn, task_id, *, lock=False):
        query = """
            SELECT t.*, e.environment, e.config AS environment_config
            FROM tasks t LEFT JOIN task_environments e ON e.task_id = t.id
            WHERE t.id = %s
        """
        if lock:
            query += " FOR UPDATE OF t"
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
