"""Platform read models used by the PENTORA web UI."""

from fastapi import APIRouter, Request

from ..api import DB, Cursor, PageSize, ResourceID
from ..tasks.service import TaskService

router = APIRouter(prefix="/api", tags=["Platform"])


@router.get("/system")
def system_info(request: Request, db: DB):
    with db.connect() as conn:
        migration = conn.execute("SELECT max(version) AS version FROM schema_migrations").fetchone()["version"]
        counts = {
            row["name"]: row["count"] for row in conn.execute(
                """
                SELECT 'tasks' AS name, count(*) AS count FROM tasks
                UNION ALL SELECT 'assets', count(*) FROM assets
                UNION ALL SELECT 'findings', count(*) FROM findings
                UNION ALL SELECT 'tools', count(*) FROM tools
                UNION ALL SELECT 'skills', count(*) FROM skills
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


@router.get("/asset-relations")
def list_asset_relations(db: DB, after_id: Cursor = 0, limit: PageSize = 100):
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT r.*, s.type AS source_type, s.identifier AS source_identifier,
                t.type AS target_type, t.identifier AS target_identifier
            FROM asset_relations r
            JOIN asset_api_records s ON s.id = r.source_asset_id
            JOIN asset_api_records t ON t.id = r.target_asset_id
            WHERE r.id > %s ORDER BY r.id LIMIT %s
            """, (after_id, limit),
        ).fetchall()


@router.get("/tasks/{task_id}/asset-graph")
def task_asset_graph(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        TaskService.read_task(conn, task_id)
        assets = conn.execute(
            """
            SELECT a.* FROM task_asset_links l JOIN asset_api_records a ON a.id = l.asset_id
            WHERE l.task_id = %s ORDER BY a.id
            """, (task_id,),
        ).fetchall()
        asset_ids = [asset["id"] for asset in assets]
        relations = []
        if asset_ids:
            relations = conn.execute(
                """
                SELECT r.*, s.type AS source_type, s.identifier AS source_identifier,
                    t.type AS target_type, t.identifier AS target_identifier
                FROM asset_relations r
                JOIN asset_api_records s ON s.id = r.source_asset_id
                JOIN asset_api_records t ON t.id = r.target_asset_id
                WHERE r.source_asset_id = ANY(%s::bigint[])
                  AND r.target_asset_id = ANY(%s::bigint[])
                ORDER BY r.id
                """, (asset_ids, asset_ids),
            ).fetchall()
    return {"assets": assets, "relations": relations}


@router.get("/tasks/{task_id}/dashboard")
def task_dashboard(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        task = TaskService.read_task(conn, task_id)
        environment = conn.execute(
            "SELECT * FROM task_environments WHERE task_id = %s", (task_id,),
        ).fetchone()
        scope = conn.execute(
            "SELECT * FROM task_scope WHERE task_id = %s ORDER BY id", (task_id,),
        ).fetchall()
        constraints = conn.execute(
            "SELECT * FROM task_constraints WHERE exploration_id = %s ORDER BY id",
            (task["exploration_id"],),
        ).fetchall()
        exploration = conn.execute(
            "SELECT * FROM explorations WHERE id = %s", (task["exploration_id"],),
        ).fetchone()
        asset_counts = {
            row["type"]: row["count"] for row in conn.execute(
                """
                SELECT a.type, count(*) AS count FROM task_asset_links l
                JOIN assets a ON a.id = l.asset_id WHERE l.task_id = %s
                GROUP BY a.type ORDER BY a.type
                """, (task_id,),
            )
        }
        finding_counts = {
            row["status"]: row["count"] for row in conn.execute(
                "SELECT status, count(*) AS count FROM findings WHERE task_id = %s GROUP BY status",
                (task_id,),
            )
        }
        usage_counts = {
            row["status"]: row["count"] for row in conn.execute(
                "SELECT status, count(*) AS count FROM tool_usage WHERE task_id = %s GROUP BY status",
                (task_id,),
            )
        }
        intent_counts = {
            row["state"]: row["count"] for row in conn.execute(
                """
                SELECT n.state, count(*) AS count FROM exploration_nodes n
                JOIN explorations e ON e.id = n.exploration_id
                WHERE e.id = %s AND n.kind = 'intent' GROUP BY n.state
                """, (task["exploration_id"],),
            )
        }
        events = conn.execute(
            "SELECT * FROM agent_events WHERE task_id = %s ORDER BY id DESC LIMIT 20", (task_id,),
        ).fetchall()
        runs = conn.execute(
            "SELECT * FROM agent_runs WHERE task_id = %s ORDER BY id DESC LIMIT 5", (task_id,),
        ).fetchall()
        notifications = conn.execute(
            "SELECT * FROM notifications WHERE task_id = %s ORDER BY id DESC LIMIT 10", (task_id,),
        ).fetchall()
    return {
        "task": task,
        "environment": environment,
        "exploration": exploration,
        "scope": scope,
        "constraints": constraints,
        "asset_counts": asset_counts,
        "finding_counts": finding_counts,
        "tool_usage_counts": usage_counts,
        "intent_counts": intent_counts,
        "events": events,
        "runs": runs,
        "notifications": notifications,
    }


@router.get("/tasks/{task_id}/timeline")
def task_timeline(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 100):
    with db.connect() as conn:
        task = TaskService.read_task(conn, task_id)
        activity = conn.execute(
            """
            SELECT 'activity' AS source, a.id, a.created_at, a.kind, a.summary, a.detail, a.metadata
            FROM activity a WHERE a.exploration_id = %s AND a.id > %s
            ORDER BY a.id DESC LIMIT %s
            """, (task["exploration_id"], after_id, limit),
        ).fetchall()
        events = conn.execute(
            """
            SELECT 'event' AS source, e.id, e.created_at, e.kind,
                '' AS summary, '' AS detail, e.payload AS metadata
            FROM agent_events e WHERE e.task_id = %s AND e.id > %s
            ORDER BY e.id DESC LIMIT %s
            """, (task_id, after_id, limit),
        ).fetchall()
    rows = [*activity, *events]
    rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
    return rows[:limit]
