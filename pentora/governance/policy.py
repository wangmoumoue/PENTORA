"""Execution policy for tools and agents (stage 5)."""

import os
from dataclasses import dataclass

from psycopg import sql


class ToolPolicyError(Exception):
    status_code = 403


class ToolTaskNotRunning(ToolPolicyError):
    status_code = 409


class ToolRateLimited(ToolPolicyError):
    status_code = 429


class ToolConcurrencyLimited(ToolPolicyError):
    status_code = 429


class ToolApprovalRequired(ToolPolicyError):
    status_code = 403


class ToolNotAllowed(ToolPolicyError):
    status_code = 403


class ToolLabRequired(ToolPolicyError):
    status_code = 403


def _env_int(name, default, minimum=1):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class ToolPolicy:
    allowlist: frozenset | None = None
    max_calls_per_minute: int = 120
    max_concurrency: int = 4
    max_tool_seconds: int = 60
    require_running: bool = False
    target_gate: bool = True

    @classmethod
    def from_env(cls):
        raw = os.environ.get("PENTORA_TOOL_ALLOWLIST", "").strip()
        allowlist = frozenset(item.strip() for item in raw.split(",") if item.strip()) or None
        return cls(
            allowlist=allowlist,
            max_calls_per_minute=_env_int("PENTORA_TOOL_RATE_LIMIT", 120),
            max_concurrency=_env_int("PENTORA_TOOL_MAX_CONCURRENCY", 4),
            max_tool_seconds=_env_int("PENTORA_TOOL_TIMEOUT_SECONDS", 60),
            require_running=os.environ.get("PENTORA_TOOL_REQUIRE_RUNNING", "").lower() in ("1", "true", "yes"),
        )

    def check_tool(self, tool_key):
        if self.allowlist is not None and tool_key not in self.allowlist:
            raise ToolNotAllowed(f"tool is not in the allowlist: {tool_key}")

    def check_task(self, conn, task_id):
        row = conn.execute("SELECT status FROM tasks WHERE id = %s", (task_id,)).fetchone()
        if row is None:
            raise ToolTaskNotRunning("task not found")
        if self.require_running and row["status"] != "running":
            raise ToolTaskNotRunning(f"task is {row['status']}; tool execution requires running")

    def acquire_slot(self, conn, task_id):
        # Serialize policy check + running-row insert per task. The lock is
        # released at transaction commit, before the tool itself runs.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"pentora-tool:{task_id}",))
        stale = conn.execute(
            sql.SQL("""
                UPDATE tool_usage SET status = 'timeout',
                    error = 'tool execution timed out', finished_at = now()
                WHERE task_id = %s AND status = 'running'
                  AND started_at < now() - make_interval(secs => %s)
                RETURNING id
            """), (task_id, self.max_tool_seconds),
        ).fetchall()
        recent = conn.execute(
            """
            SELECT count(*) AS count FROM tool_usage
            WHERE task_id = %s AND ts > now() - interval '1 minute'
            """, (task_id,),
        ).fetchone()["count"]
        if recent >= self.max_calls_per_minute:
            raise ToolRateLimited("task tool rate limit exceeded")
        running = conn.execute(
            "SELECT count(*) AS count FROM tool_usage WHERE task_id = %s AND status = 'running'",
            (task_id,),
        ).fetchone()["count"]
        if running >= self.max_concurrency:
            raise ToolConcurrencyLimited("task tool concurrency limit exceeded")
        return len(stale)

    def check_lab_environment(self, conn, task_id, tool_key):
        if tool_key != "lab_vulnerability_case":
            return
        row = conn.execute(
            "SELECT environment, config FROM task_environments WHERE task_id = %s",
            (task_id,),
        ).fetchone()
        if row is None:
            raise ToolLabRequired("controlled validation requires a task environment")
        config = row["config"] or {}
        environment = (row["environment"] or "").casefold()
        network = str(config.get("network", "")).casefold()
        if not (environment.startswith("lab") or network in ("isolated", "lab")):
            raise ToolLabRequired("controlled validation is restricted to the lab environment")

    def check_target_gate(self, conn, task_id, intent_id):
        task = conn.execute(
            "SELECT target_gate FROM tasks WHERE id = %s", (task_id,),
        ).fetchone()
        if task is None or not task["target_gate"]:
            return
        if intent_id is None:
            raise ToolApprovalRequired("target gate requires an approved intent asset")
        assets = [row["asset_id"] for row in conn.execute(
            "SELECT asset_id FROM exploration_anchors WHERE node_id = %s", (intent_id,),
        ).fetchall()]
        if not assets:
            raise ToolApprovalRequired("target gate requires an approved intent asset")
        decisions = {
            row["asset_id"]: row["decision"] for row in conn.execute(
                """
                SELECT DISTINCT ON (asset_id) asset_id, decision
                FROM task_target_approvals
                WHERE task_id = %s AND asset_id = ANY(%s)
                ORDER BY asset_id, id DESC
                """, (task_id, assets),
            ).fetchall()
        }
        missing = [asset_id for asset_id in assets if decisions.get(asset_id) != "approved"]
        if missing:
            raise ToolApprovalRequired(f"targets are not approved: {missing}")
