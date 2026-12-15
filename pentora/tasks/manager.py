"""Top-level task admission, control, and recovery."""

import logging
from threading import RLock

from psycopg import DataError, IntegrityError
from psycopg.types.json import Jsonb

from .execution import TemporaryAgent, TemporaryEngine
from .service import InvalidTransition, TaskService, utc_now

logger = logging.getLogger(__name__)

TERMINAL = {"done", "failed", "timeout"}


class TaskManager(TaskService):
    def __init__(self, database, *, engine=None, agent=None):
        super().__init__(database)
        self.engine = engine if engine is not None else TemporaryEngine()
        self.agent = agent if agent is not None else TemporaryAgent()
        self._lock = RLock()

    def create(self, data):
        with self._lock:
            task = super().create(data)
            task_id = task["id"]
            self.agent.seed(task_id)
            self.agent.fingerprint(task_id)
            if data.get("seed_first_intent"):
                self.agent.seed_first_intent(task_id)
            return self._admit(task_id, "bootstrap")

    @staticmethod
    def _limit(conn):
        settings = dict(
            (row["key"], row["value"].strip()) for row in conn.execute(
                "SELECT key, value FROM settings WHERE key IN "
                "('task_concurrency_enabled', 'task_concurrency_limit')",
            )
        )
        if settings.get("task_concurrency_enabled") != "true":
            return None
        try:
            limit = int(settings.get("task_concurrency_limit", "5"))
        except ValueError:
            return 5
        return limit if limit > 0 else 5

    @staticmethod
    def _candidates(conn, queued):
        return conn.execute(
            """
            SELECT id, queue_mode, first_run_at, exploration_id
            FROM tasks WHERE deleted_at IS NULL AND paused = false AND queued = %s
              AND status NOT IN ('done', 'failed', 'timeout')
            ORDER BY COALESCE(queued_at, created_at), id
            """, (queued,),
        ).fetchall()

    def _admit(self, task_id, mode, *, action=None, promote=False):
        with self.database.connect() as conn:
            task = self.read_task(conn, task_id, lock=True)
            previous = task["status"]
            paused = task["paused"] or previous == "paused"
            if action == "resume" and (not paused or previous in TERMINAL):
                raise InvalidTransition("only a paused nonterminal task can be resumed")
            if action == "start" and (previous != "created" or paused):
                raise InvalidTransition(f"cannot start a {previous} task")
            if promote and (not task["queued"] or paused or previous in TERMINAL):
                return task
            if mode is None or task["queued"]:
                mode = self._resume_mode(conn, task)

            limit = self._limit(conn)
            queued = False
            if limit is not None:
                occupied = sum(
                    self.engine.ready_for(row["id"])
                    for row in self._candidates(conn, False) if row["id"] != task_id
                )
                earlier = not promote and any(
                    self.engine.ready_for(row["id"])
                    for row in self._candidates(conn, True) if row["id"] != task_id
                )
                queued = not self.engine.ready_for(task_id) or occupied >= limit or earlier
            if promote and queued:
                return task
            if queued or paused or task["queued"]:
                self.engine.pause(task_id)
            explicit_start = action == "start" or (promote and previous == "running") or task["timeout_seconds"] > 0
            status = (
                "running" if action in ("start", "resume")
                or action == "revive" and (paused or previous in TERMINAL) else previous
            )
            now = utc_now()
            conn.execute(
                """
                UPDATE tasks SET status = %(status)s, paused = false, paused_at = NULL,
                  queued = %(queued)s,
                  queued_at = CASE WHEN %(queued)s THEN COALESCE(queued_at, %(now)s) END,
                  queue_mode = CASE WHEN %(queued)s THEN %(mode)s ELSE '' END,
                  completed_at = NULL, end_reason = '',
                  first_run_at = CASE
                    WHEN %(reset)s AND %(queued)s THEN NULL
                    WHEN %(reset)s AND timeout_seconds > 0 THEN %(now)s
                    WHEN %(start)s AND NOT %(queued)s THEN COALESCE(first_run_at, %(now)s)
                    ELSE first_run_at END,
                  deadline_at = CASE
                    WHEN %(reset)s AND %(queued)s THEN NULL
                    WHEN %(reset)s AND timeout_seconds > 0
                      THEN %(now)s + make_interval(secs => timeout_seconds)
                    WHEN paused_at IS NOT NULL AND deadline_at IS NOT NULL
                      THEN deadline_at + (%(now)s - paused_at)
                    WHEN %(start)s AND NOT %(queued)s AND deadline_at IS NULL AND timeout_seconds > 0
                      THEN %(now)s + make_interval(secs => timeout_seconds)
                    ELSE deadline_at END
                WHERE id = %(id)s
                """,
                {"id": task_id, "status": status, "queued": queued, "now": now, "mode": mode,
                 "start": explicit_start, "reset": previous == "timeout"},
            )
            if action:
                self.record_activity(conn, task["exploration_id"], action,
                                     "paused" if paused else previous, "queued" if queued else status, now)
            updated = self.read_task(conn, task_id)

        if paused:
            self.engine.refresh_deadline(task_id)
        if not queued:
            if mode == "bootstrap":
                if paused or task["queued"]:
                    self.engine.resume(task_id)
                self.agent.create_goals(task_id)
                self.engine.run(task_id)
            else:
                self.engine.run(task_id)
                self.engine.resume(task_id)
                self.engine.refresh_deadline(task_id)
        if action == "resume":
            self.engine.resume_planning(task_id)
        return updated

    @staticmethod
    def _resume_mode(conn, task):
        if task["queue_mode"] in {"bootstrap", "resume"}:
            return task["queue_mode"]
        if task["first_run_at"] is None and conn.execute(
            "SELECT 1 FROM exploration_nodes WHERE exploration_id = %s AND kind = 'goal' LIMIT 1",
            (task["exploration_id"],),
        ).fetchone() is None:
            return "bootstrap"
        return "resume"

    def control(self, task_id, action):
        with self._lock:
            if action in ("start", "resume"):
                task = self._admit(task_id, "resume" if action == "start" else None, action=action)
            elif action == "pause":
                task = self._pause(task_id)
                self.reconcile()
            elif action == "resume_planning":
                task = self.get(task_id)
                if task["status"] in TERMINAL:
                    raise InvalidTransition("a terminal task cannot resume planning")
                if task["paused"] or task["status"] == "paused":
                    task = self._admit(task_id, None, action="resume")
                else:
                    if not task["queued"]:
                        self.engine.resume(task_id)
                    self.engine.resume_planning(task_id)
            else:
                task = super().control(task_id, action)
                self.engine.cancel(task_id)
                self.agent.cancel_chat(task_id)
                self.reconcile()
            if task["paused"]:
                return {**task, "status": "paused"}
            return task

    def _pause(self, task_id):
        barrier_installed = False
        try:
            with self.database.connect() as conn:
                task = self.read_task(conn, task_id, lock=True)
                if task["paused"] or task["status"] in TERMINAL | {"paused"}:
                    raise InvalidTransition("cannot pause a paused or terminal task")
                self.engine.pause(task_id)
                barrier_installed = not task["queued"]
                now = utc_now()
                conn.execute(
                    "UPDATE tasks SET paused = true, paused_at = %s, queued = false, queued_at = NULL WHERE id = %s",
                    (now, task_id),
                )
                self.record_activity(conn, task["exploration_id"], "pause", task["status"], "paused", now)
                updated = self.read_task(conn, task_id)
        except Exception:
            if barrier_installed:
                self.engine.resume(task_id)
            raise
        self.agent.cancel_chat(task_id)
        return updated

    def goal_changed(self, task_id):
        with self._lock:
            self.engine.notify_goal(task_id)
            return self._admit(task_id, "resume", action="revive")

    def extend(self, task_id, seconds):
        with self._lock:
            with self.database.connect() as conn:
                task = self.read_task(conn, task_id, lock=True)
                if task["status"] in TERMINAL:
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
            self.engine.refresh_deadline(task_id)
            deadline = int(row["deadline_at"].timestamp()) if row["deadline_at"] else 0
            return {
                "id": str(task_id), "added_seconds": seconds, "timeout_seconds": row["timeout_seconds"],
                "deadline_at": deadline, "remaining_seconds": max(0, deadline - int(utc_now().timestamp())),
            }

    def delete(self, task_id):
        with self._lock:
            super().delete(task_id)
            self.engine.cancel(task_id)
            self.agent.cancel_chat(task_id)
            self.reconcile()

    def reconcile(self):
        with self._lock:
            with self.database.connect() as conn:
                expired = conn.execute(
                    """
                    UPDATE tasks SET status = 'timeout', completed_at = now(), end_reason = 'timeout',
                      queued = false, queued_at = NULL, queue_mode = ''
                    WHERE deleted_at IS NULL AND paused = false AND status IN ('created', 'running')
                      AND deadline_at <= now() RETURNING id, exploration_id
                    """,
                ).fetchall()
                for task in expired:
                    self.record_activity(conn, task["exploration_id"], "timeout", None, "timeout", utc_now())
                if self._limit(conn) is not None:
                    for task in self._candidates(conn, False):
                        task_id = task["id"]
                        if self.engine.ready_for(task_id):
                            continue
                        mode = self._resume_mode(conn, task)
                        self.engine.pause(task_id)
                        conn.execute(
                            "UPDATE tasks SET queued = true, queued_at = now(), queue_mode = %s WHERE id = %s",
                            (mode, task_id),
                        )
                queued = self._candidates(conn, True)
            for task in expired:
                self.engine.cancel(task["id"])
                self.agent.cancel_chat(task["id"])
            for task in queued:
                self._admit(task["id"], None, promote=True)

    @staticmethod
    def _flush_activity_outbox(conn):
        rows = conn.execute(
            """
            SELECT o.id, o.exploration_id, o.payload, o.attempts
            FROM activity_outbox o
            JOIN tasks t ON t.exploration_id = o.exploration_id AND t.deleted_at IS NULL
            ORDER BY o.id FOR UPDATE OF o
            """,
        ).fetchall()
        for row in rows:
            if isinstance(row["payload"], dict):
                try:
                    with conn.transaction():
                        conn.execute(
                            """
                            INSERT INTO activity (
                                exploration_id, node_id, worker, kind, tool, tool_use_id,
                                is_error, summary, detail, metadata, input_tokens,
                                output_tokens, cache_read_tokens, cache_write_tokens, main_seg
                            )
                            SELECT %s, node_id, NULLIF(worker, ''), NULLIF(kind, ''),
                                   NULLIF(tool, ''), NULLIF(tool_use_id, ''), COALESCE(is_error, false),
                                   NULLIF(summary, ''), NULLIF(detail, ''), COALESCE(metadata, '{}'),
                                   input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, main_seg
                            FROM jsonb_to_record(%s) AS activity(
                                 node_id bigint, worker text, kind text, tool text, tool_use_id text,
                                 is_error boolean, summary text, detail text, metadata jsonb,
                                 input_tokens int, output_tokens int, cache_read_tokens int,
                                 cache_write_tokens int, main_seg int)
                            """, (row["exploration_id"], Jsonb(row["payload"])),
                        )
                except (DataError, IntegrityError) as exc:
                    if row["attempts"] < 4:
                        conn.execute(
                            "UPDATE activity_outbox SET attempts = attempts + 1, last_error = %s WHERE id = %s",
                            (str(exc), row["id"]),
                        )
                        continue
                    logger.warning("Dropping task activity after five attempts: %s", row["id"])
            conn.execute("DELETE FROM activity_outbox WHERE id = %s", (row["id"],))

    def recover(self):
        with self._lock:
            with self.database.connect() as conn:
                self._flush_activity_outbox(conn)
                conn.execute(
                    """
                    UPDATE exploration_nodes n SET state = 'open', completed_at = NULL,
                      blocked_reason = NULL, unclaim_token = NULL
                    FROM tasks t WHERE n.exploration_id = t.exploration_id AND t.deleted_at IS NULL
                      AND n.kind = 'intent' AND n.state = 'running'
                      AND (n.last_heartbeat_at IS NULL OR n.last_heartbeat_at < now() - interval '90 seconds')
                    """,
                )
                tasks = conn.execute(
                    "SELECT id, paused, status FROM tasks WHERE deleted_at IS NULL AND NOT queued "
                    "AND status NOT IN ('done', 'failed', 'timeout') "
                    "AND (deadline_at IS NULL OR deadline_at > now() OR paused)",
                ).fetchall()
            for task in tasks:
                if task["paused"] or task["status"] == "paused":
                    self.engine.pause(task["id"])
                self.engine.run(task["id"])
                self.engine.refresh_deadline(task["id"])
            self.reconcile()
