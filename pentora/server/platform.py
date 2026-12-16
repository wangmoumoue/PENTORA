"""System and manual task read APIs."""

from fastapi import APIRouter

from pentora.server.api import DB

router = APIRouter(prefix="/api", tags=["Platform"])


@router.get("/system")
def system_info(db: DB):
    with db.connect() as conn:
        migration = conn.execute("SELECT max(version) AS version FROM schema_migrations").fetchone()["version"]
        counts = {
            row["name"]: row["count"] for row in conn.execute(
                """
                SELECT 'tasks' AS name, count(*) AS count FROM tasks WHERE deleted_at IS NULL
                UNION ALL SELECT 'assets', count(*) FROM assets
                UNION ALL SELECT 'findings', count(*) FROM findings
                """
            )
        }
    return {
        "name": "PENTORA",
        "version": "0.10.0",
        "migration": migration,
        "counts": counts,
        "docs": "/docs",
    }
