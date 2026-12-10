"""Platform read models used by the PENTORA web UI."""

from fastapi import APIRouter, Request
from psycopg import sql

from ..api import DB, Cursor, PageSize, ResourceID
from ..tasks.models import TaskRecord
from ..tasks.service import TaskService

router = APIRouter(prefix="/api", tags=["Platform"])


@router.get("/system")
def system_info(request: Request, db: DB):
    with db.connect() as conn:
        migration = conn.execute("SELECT max(version) AS version FROM schema_migrations").fetchone()["version"]
        counts = {
            row["name"]: row["count"] for row in conn.execute(
                """
                SELECT 'tasks' AS name, count(*) AS count FROM tasks WHERE deleted_at IS NULL
                UNION ALL SELECT 'assets', count(*) FROM assets
                UNION ALL SELECT 'findings', count(*) FROM findings
                UNION ALL SELECT 'tools', count(*) FROM tools
                UNION ALL SELECT 'mcp_servers', count(*) FROM mcp_servers
                """
            )
        }
    provider = getattr(request.app.state, "llm", None)
    return {
        "name": "PENTORA",
        "version": "0.10.0",
        "migration": migration,
        "counts": counts,
        "llm": {
            "enabled": provider is not None,
            "model": getattr(provider, "model", None) if provider is not None else None,
        },
        "ui": "/ui/",
        "docs": "/docs",
    }


@router.get("/tasks/{task_id}/dashboard")
def task_dashboard(task_id: ResourceID, db: DB):
    context = TaskService(db).context(task_id)
    with db.connect() as conn:
        finding_counts = {
            row["status"]: row["count"] for row in conn.execute(
                "SELECT status, count(*) AS count FROM findings WHERE task_id = %s GROUP BY status",
                (task_id,),
            )
        }
        usage_counts = {
            row["tool_key"]: row["count"] for row in conn.execute(
                "SELECT tool_key, count(*) AS count FROM tool_usage WHERE task_id = %s GROUP BY tool_key",
                (task_id,),
            )
        }
        intent_counts = {
            row["state"]: row["count"] for row in conn.execute(
                """
                SELECT state, count(*) AS count FROM exploration_nodes
                WHERE exploration_id = %s AND kind = 'intent' GROUP BY state
                """, (context["task"]["exploration_id"],),
            )
        }
    context["task"] = TaskRecord.model_validate(context["task"]).model_dump(exclude_none=True)
    return {
        **context,
        "asset_counts": context["assets"]["by_type"],
        "finding_counts": finding_counts,
        "tool_usage_counts": usage_counts,
        "intent_counts": intent_counts,
    }


@router.get("/tasks/{task_id}/timeline")
def task_timeline(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 100):
    with db.connect() as conn:
        task = TaskService.read_task(conn, task_id)
        return conn.execute(
            """
            SELECT 'activity' AS source, a.id, a.created_at, a.kind, a.summary, a.detail, a.metadata
            FROM activity a WHERE a.exploration_id = %s AND a.id > %s
            ORDER BY a.id DESC LIMIT %s
            """, (task["exploration_id"], after_id, limit),
        ).fetchall()

def _execution_history(db, task_id, table, after_id, limit):
    with db.connect() as conn:
        TaskService.read_task(conn, task_id)
        exists = conn.execute("SELECT to_regclass(%s) AS relation", (table,)).fetchone()["relation"]
        if exists is None:
            return []
        query = sql.SQL(
            "SELECT * FROM {} WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s"
        ).format(sql.Identifier(table))
        return conn.execute(query, (task_id, after_id, limit)).fetchall()


@router.get("/tasks/{task_id}/agents/events")
def task_agent_events(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _execution_history(db, task_id, "agent_events", after_id, limit)


@router.get("/tasks/{task_id}/agents/runs")
def task_agent_runs(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _execution_history(db, task_id, "agent_runs", after_id, limit)
