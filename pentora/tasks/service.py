"""Persist manual task records and lifecycle activity in the ARTEX schema."""

import logging
from datetime import datetime, timezone

from psycopg import sql
from psycopg.types.json import Jsonb

from ..graphs.asset.scope import ScopeStore, snapshot_company_egress
from .models import empty_metrics, rfc3339, task_dto

logger = logging.getLogger(__name__)

TRANSITIONS = {
    "start": {"created": "running"},
    "pause": {"running": "paused"},
    "resume": {"paused": "running"},
    "stop": {"created": "done", "running": "done", "paused": "done"},
}


# Read relationship metadata with the task row. Company scope approval is resolved by governance.
TASK_SELECT = """
    SELECT t.*, (t.pinned_at IS NOT NULL) AS pinned,
           category.name AS category_name,
           ARRAY(
               SELECT relation.source_task_id FROM task_relations relation
               WHERE relation.task_id = t.id
               ORDER BY relation.created_at, relation.source_task_id
           ) AS source_task_ids,
           ARRAY(
               SELECT scope.company_id FROM task_scope scope
               WHERE scope.task_id = t.id AND scope.kind = 'company'
                 AND scope.company_id IS NOT NULL
               ORDER BY scope.id
           ) AS company_ids,
           ARRAY(
               SELECT chain.profile_id FROM task_llm_profiles chain
               WHERE chain.task_id = t.id
               ORDER BY chain.position
           ) AS llm_profile_ids,
           CASE
               WHEN NOT EXISTS (
                   SELECT 1 FROM task_llm_profiles chain WHERE chain.task_id = t.id
               ) THEN 'default'
               WHEN EXISTS (
                   SELECT 1 FROM task_llm_profiles chain WHERE chain.task_id = t.id
                   AND chain.profile_id = t.active_llm_profile_id AND chain.status = 'ready'
               ) THEN 'ready'
               ELSE 'chain_exhausted'
           END AS llm_failover_state,
           (
               SELECT chain.last_error FROM task_llm_profiles chain
               WHERE chain.task_id = t.id AND chain.exhausted_at IS NOT NULL
               ORDER BY chain.exhausted_at DESC, chain.position LIMIT 1
           ) AS llm_failover_reason
    FROM tasks t LEFT JOIN task_categories category ON category.id = t.category_id
"""


TASK_METRICS_SQL = """
    SELECT task.exploration_id,
           COALESCE(token_metrics.input_tokens, 0) AS input_tokens,
           COALESCE(token_metrics.output_tokens, 0) AS output_tokens,
           COALESCE(token_metrics.cache_read_tokens, 0) AS cache_read_tokens,
           COALESCE(token_metrics.cache_write_tokens, 0) AS cache_write_tokens,
           COALESCE(latest_activity.created_at, 0) AS last_activity_unix,
           COALESCE(goal_metrics.total, 0) AS goals_total,
           COALESCE(goal_metrics.met, 0) AS goals_met,
           COALESCE(intent_metrics.running, 0) AS in_flight,
           COALESCE(finding_metrics.critical, 0) AS critical,
           COALESCE(finding_metrics.high, 0) AS high,
           COALESCE(finding_metrics.medium, 0) AS medium,
           COALESCE(finding_metrics.low, 0) AS low
    FROM tasks task
    LEFT JOIN LATERAL (
        SELECT SUM(input_tokens) AS input_tokens,
               SUM(output_tokens) AS output_tokens,
               SUM(cache_read_tokens) AS cache_read_tokens,
               SUM(cache_write_tokens) AS cache_write_tokens
        FROM activity
        WHERE exploration_id = task.exploration_id AND kind = 'result'
    ) token_metrics ON true
    LEFT JOIN LATERAL (
        SELECT EXTRACT(EPOCH FROM activity.created_at)::bigint AS created_at
        FROM activity
        WHERE activity.exploration_id = task.exploration_id
        ORDER BY activity.created_at DESC
        LIMIT 1
    ) latest_activity ON true
    LEFT JOIN LATERAL (
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE state = 'met') AS met
        FROM exploration_nodes
        WHERE exploration_id = task.exploration_id AND kind = 'goal'
    ) goal_metrics ON true
    LEFT JOIN LATERAL (
        SELECT COUNT(*) AS running
        FROM exploration_nodes
        WHERE exploration_id = task.exploration_id AND kind = 'intent' AND state = 'running'
    ) intent_metrics ON true
    LEFT JOIN LATERAL (
        SELECT COUNT(*) FILTER (WHERE severity = 'critical') AS critical,
               COUNT(*) FILTER (WHERE severity = 'high') AS high,
               COUNT(*) FILTER (WHERE severity = 'medium') AS medium,
               COUNT(*) FILTER (WHERE severity = 'low') AS low
        FROM findings
        WHERE task_id = task.id
    ) finding_metrics ON true
    WHERE task.deleted_at IS NULL
"""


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
        for key, limit in (("name", 200), ("description", 4000), ("goal", 4000)):
            value = data.get(key, "" if key in ("description", "name") else None)
            if not isinstance(value, str) or len(value.strip()) > limit:
                raise ValueError(f"{key} must be a string of at most {limit} characters")
            fields[key] = value.strip()
            if "\x00" in fields[key]:
                raise ValueError(f"{key} cannot contain a NUL character")
            fields[key].encode("utf-8")
            if key == "goal" and not fields[key]:
                raise ValueError(f"{key} is required")
        category_id = data.get("category_id")
        company_id = data.get("company_id")
        timeout_seconds = data.get("timeout_seconds", 0)
        plan_heartbeat_seconds = max(600, int(data.get("plan_heartbeat_seconds", 300)))
        plan_quiet_mode = bool(data.get("plan_quiet_mode", True))
        coverage_enabled = bool(data.get("coverage_enabled", True))
        target_gate = bool(data.get("target_gate", False))
        parent_ref = data.get("parent_ref")
        source_task_ids = []
        for raw in data.get("source_task_ids") or []:
            try:
                source_id = int(str(raw).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid source task id") from exc
            if source_id <= 0 or source_id in source_task_ids:
                raise ValueError("invalid or duplicate source task id")
            source_task_ids.append(source_id)
        company_ids = []
        for raw in data.get("company_ids") or []:
            try:
                linked_id = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid company id") from exc
            if linked_id <= 0:
                raise ValueError("invalid company id")
            if linked_id not in company_ids:
                company_ids.append(linked_id)

        with self.database.connect() as conn:
            if category_id is not None and conn.execute(
                "SELECT 1 FROM task_categories WHERE id = %s", (category_id,),
            ).fetchone() is None:
                raise ValueError("task category not found")
            if company_id is not None and conn.execute(
                "SELECT 1 FROM companies WHERE id = %s", (company_id,),
            ).fetchone() is None:
                raise ValueError("company not found")
            if source_task_ids:
                found = {
                    row["id"] for row in conn.execute(
                        "SELECT id FROM tasks WHERE id = ANY(%s) AND deleted_at IS NULL",
                        (source_task_ids,),
                    )
                }
                missing = [value for value in source_task_ids if value not in found]
                if missing:
                    raise ValueError(f"source task #{missing[0]} not found")
            if company_ids:
                found = {
                    row["id"] for row in conn.execute(
                        "SELECT id FROM companies WHERE id = ANY(%s)", (company_ids,),
                    )
                }
                missing = [value for value in company_ids if value not in found]
                if missing:
                    raise ValueError(f"company #{missing[0]} not found")
            if not fields["description"]:
                fields["description"] = "Unnamed task"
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
                    name, description, goal, status, exploration_id,
                    category_id, company_id, timeout_seconds, plan_heartbeat_seconds,
                    plan_quiet_mode, coverage_enabled, target_gate, parent_ref,
                    created_at, updated_at
                ) VALUES (
                    %(name)s, %(description)s, %(goal)s, 'created',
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
            for source_id in source_task_ids:
                conn.execute(
                    "INSERT INTO task_relations(task_id, source_task_id) VALUES (%s, %s)",
                    (task_id, source_id),
                )
            for linked_id in company_ids:
                conn.execute(
                    """
                    INSERT INTO task_scope(task_id, kind, company_id, source, reason, approved_by_operator)
                    VALUES (%s, 'company', %s, 'manual',
                            'associated with company at task creation', true)
                    ON CONFLICT DO NOTHING
                    """, (task_id, linked_id),
                )
            for linked_id in company_ids:
                snapshot_company_egress(conn, task_id, linked_id)
            self.record_activity(conn, exploration_id, "create", None, "created", now)
            task = self.read_task(conn, task_id)
        logger.info(
            "task lifecycle", extra={"task_id": task_id, "action": "create", "status": "created"},
        )
        return task

    def list(self, after_id, limit):
        with self.database.connect() as conn:
            rows = conn.execute(
                TASK_SELECT + "WHERE t.id > %s AND t.deleted_at IS NULL ORDER BY t.id LIMIT %s",
                (after_id, limit),
            )
            return rows.fetchall()

    @staticmethod
    def _metrics_all(conn):
        return {row["exploration_id"]: row for row in conn.execute(TASK_METRICS_SQL)}

    @staticmethod
    def _metrics(conn, exploration_id):
        row = conn.execute(
            TASK_METRICS_SQL + " AND task.exploration_id = %s", (exploration_id,),
        ).fetchone()
        return row or empty_metrics()

    def list_dtos(self, company_id=None):
        with self.database.connect() as conn:
            rows = conn.execute(
                TASK_SELECT
                + """
                WHERE t.deleted_at IS NULL
                ORDER BY (t.pinned_at IS NOT NULL) DESC, t.pinned_at DESC NULLS LAST, t.id DESC
                """
            ).fetchall()
            metrics = self._metrics_all(conn)
        dtos = []
        for row in rows:
            if company_id is not None and company_id not in (row["company_ids"] or []):
                continue
            dtos.append(task_dto(row, metrics.get(row["exploration_id"], empty_metrics())))
        return dtos

    def dto(self, task, *, include_planning=False, include_metrics=True):
        with self.database.connect() as conn:
            metrics = self._metrics(conn, task["exploration_id"]) if include_metrics else empty_metrics()
            planning = None
            if include_planning:
                row = conn.execute(
                    """
                    SELECT state, reason, failures, next_check_at
                    FROM planner_progress WHERE exploration_id = %s
                    """, (task["exploration_id"],),
                ).fetchone()
                if row is not None:
                    planning = {
                        "state": row["state"],
                        "reason": row["reason"],
                        "failures": row["failures"],
                        "next_check_at": rfc3339(row["next_check_at"]) if row["next_check_at"] else None,
                    }
        return task_dto(task, metrics, planning)

    def get(self, task_id):
        with self.database.connect() as conn:
            return self.read_task(conn, task_id)

    def control(self, task_id, action):
        if not isinstance(action, str) or action not in TRANSITIONS:
            raise ValueError("action must be start, pause, resume or stop")
        with self.database.connect() as conn:
            task = self.read_task(conn, task_id, lock=True)
            current = task["status"]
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
                    completed_at = CASE WHEN %(action)s = 'stop' THEN %(now)s ELSE completed_at END,
                    end_reason = CASE WHEN %(action)s = 'stop' THEN 'operator_stop' ELSE '' END,
                    queued = false, queued_at = NULL, queue_mode = ''
                WHERE id = %(task_id)s
                """,
                {"status": status, "action": action, "now": now, "task_id": task_id},
            )
            self.record_activity(conn, task["exploration_id"], action, current, status, now)
            task = self.read_task(conn, task_id)
        logger.info(
            "task lifecycle",
            extra={"task_id": task_id, "action": action, "status": status},
        )
        return task

    def extend(self, task_id, seconds):
        with self.database.connect() as conn:
            task = self.read_task(conn, task_id, lock=True)
            if task["status"] in ("done", "failed", "timeout"):
                raise InvalidTransition("cannot extend a terminal task")
            if task["timeout_seconds"] <= 0:
                raise InvalidTransition(
                    "task has no timeout configured (timeout_seconds=0); cannot extend an unbounded task"
                )
            row = conn.execute(
                """
                UPDATE tasks SET timeout_seconds = timeout_seconds + %(seconds)s,
                  deadline_at = CASE
                    WHEN deadline_at IS NOT NULL
                      THEN greatest(deadline_at, now()) + make_interval(secs => %(seconds)s)
                    WHEN first_run_at IS NOT NULL THEN now() + make_interval(secs => %(seconds)s)
                  END
                WHERE id = %(id)s RETURNING timeout_seconds, deadline_at
                """, {"id": task_id, "seconds": seconds},
            ).fetchone()
        deadline = int(row["deadline_at"].timestamp()) if row["deadline_at"] else 0
        return {
            "id": str(task_id), "added_seconds": seconds, "timeout_seconds": row["timeout_seconds"],
            "deadline_at": deadline, "remaining_seconds": max(0, deadline - int(utc_now().timestamp())),
        }

    def activity(self, task_id, after_id, limit):
        with self.database.connect() as conn:
            task = self.read_task(conn, task_id)
            return conn.execute(
                """
                SELECT id, %s::bigint AS task_id, metadata->>'action' AS action,
                       metadata->>'previous_status' AS previous_status,
                       metadata->>'status' AS status, created_at
                FROM activity WHERE exploration_id = %s AND kind = 'task_lifecycle' AND id > %s
                ORDER BY id LIMIT %s
                """, (task_id, task["exploration_id"], after_id, limit),
            ).fetchall()

    def update(self, task_id, data):
        allowed = {"name", "category_id", "pinned", "plan_quiet_mode", "target_gate"}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"unsupported task fields: {', '.join(sorted(unknown))}")
        for key in ("pinned", "plan_quiet_mode", "target_gate"):
            if key in data and not isinstance(data[key], bool):
                raise ValueError(f"{key} must be a boolean")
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
            conn.execute(
                "UPDATE assets SET task_ids = array_remove(task_ids, %s) WHERE %s = ANY(task_ids)",
                (task_id, task_id),
            )
            conn.execute("DELETE FROM tasks WHERE id = %s", (task_id,))
            conn.execute("DELETE FROM explorations WHERE id = %s", (task["exploration_id"],))
        logger.info(
            "task deleted", extra={"task_id": task_id, "action": "delete"},
        )

    def context(self, task_id):
        """Read the task record, scope, constraints and asset counts in one snapshot."""
        with self.database.connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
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
            "scope": presented_scope,
            "company_scope": presented_company_scope,
            "constraints": constraints,
            "exploration": exploration,
            "assets": {"total": assets, "by_type": counts},
        }

    @staticmethod
    def read_task(conn, task_id, *, lock=False):
        query = TASK_SELECT + "WHERE t.id = %s AND t.deleted_at IS NULL"
        if lock:
            query += " FOR UPDATE OF t"
        row = conn.execute(query, (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(f"task {task_id} not found")
        return row

    @staticmethod
    def record_activity(conn, exploration_id, action, previous, status, now):
        conn.execute(
            """
            INSERT INTO activity (exploration_id, kind, summary, metadata, created_at)
            VALUES (%s, 'task_lifecycle', %s, %s, %s)
            """,
            (
                exploration_id,
                f"Task {action}: {status}",
                Jsonb({"action": action, "previous_status": previous, "status": status}),
                now,
            ),
        )
