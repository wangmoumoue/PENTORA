"""Manual goal records stored as exploration nodes."""

from fastapi import APIRouter, Depends, Request
from psycopg.types.json import Jsonb

from pentora.server.api import DB, ResourceID, require_json
from pentora.graphs.exploration.models import GoalWrite
from pentora.server.exploration import exploration, require_row

router = APIRouter(prefix="/api/tasks/{task_id}/goals", tags=["Exploration Graph"])
JSON = [Depends(require_json)]


def goal_response(row):
    payload = row["payload"]
    result = {
        "id": str(row["id"]), "text": payload.get("text", ""), "state": row["state"],
        "ts": row["created_at"].isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    if row["origin"]:
        result["origin"] = row["origin"]
    if payload.get("vulnclass"):
        result["vulnclass"] = payload["vulnclass"]
    return result


@router.get("")
def list_goals(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        rows = conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s AND kind = 'goal' ORDER BY id DESC LIMIT 10000",
            (exp_id,),
        ).fetchall()
    return {"goals": [goal_response(row) for row in rows]}


@router.post("", dependencies=JSON)
def add_goal(task_id: ResourceID, body: GoalWrite, db: DB, request: Request):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id, lock=True)["id"]
        row = conn.execute(
            """
            INSERT INTO exploration_nodes (exploration_id, kind, payload, state, origin)
            VALUES (%s, 'goal', %s, 'open', 'human') RETURNING *
            """, (exp_id, Jsonb(body.payload())),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
            SELECT exploration_id, id, 'spawns', %s FROM exploration_nodes
            WHERE exploration_id = %s AND kind = 'fact' AND state = 'origin'
            ORDER BY id LIMIT 1
            ON CONFLICT DO NOTHING
            """, (row["id"], exp_id),
        )
    request.app.state.tasks.goal_changed(task_id)
    return goal_response(row)


@router.patch("/{goal_id}", dependencies=JSON)
def edit_goal(task_id: ResourceID, goal_id: ResourceID, body: GoalWrite, db: DB, request: Request):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        row = require_row(conn.execute(
            """
            UPDATE exploration_nodes SET payload = %s
            WHERE exploration_id = %s AND id = %s AND kind = 'goal' RETURNING *
            """, (Jsonb(body.payload()), exp_id, goal_id),
        ).fetchone(), "goal")
    request.app.state.tasks.goal_changed(task_id)
    return goal_response(row)


@router.delete("/{goal_id}")
def delete_goal(task_id: ResourceID, goal_id: ResourceID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        require_row(conn.execute(
            "DELETE FROM exploration_nodes WHERE exploration_id = %s AND id = %s AND kind = 'goal' RETURNING id",
            (exp_id, goal_id),
        ).fetchone(), "goal")
    return {"ok": True}
