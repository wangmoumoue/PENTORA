"""Task-scoped API for manual exploration records and asset coverage."""

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from ...api import DB, MAX_ID, Cursor, PageSize, ResourceID, require_json
from .models import (
    ActivityWrite,
    AnchorRecord,
    ConstraintWrite,
    EdgeKind,
    EdgeRecord,
    EdgeWrite,
    ExplorationRecord,
    ExplorationStatus,
    GraphSnapshot,
    IntentClaim,
    IntentHeartbeat,
    IntentSettle,
    IntentState,
    IntentUpdate,
    IntentWrite,
    NodeRecord,
    NodeWrite,
)

SnapshotID = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
router = APIRouter(prefix="/api/tasks/{task_id}/exploration", tags=["Exploration Graph"])
JSON = [Depends(require_json)]
FINISHED = {
    "met", "abandoned", "confirmed", "dismissed", "consumed",
    "done", "blocked", "exhausted", "stopped", "deleted", "superseded",
}
INTENT_FINISHED = {"done", "blocked", "exhausted", "stopped", "deleted"}


def require_row(row, resource):
    if row is None:
        raise HTTPException(404, f"{resource} not found in this task")
    return row


def exploration(conn, task_id, *, lock=False):
    query = """
        SELECT e.* FROM explorations e
        JOIN tasks t ON t.exploration_id = e.id
        WHERE t.id = %s AND t.deleted_at IS NULL
    """
    if lock:
        query += " FOR UPDATE OF e"
    return require_row(conn.execute(query, (task_id,)).fetchone(), "exploration")


def node(conn, exploration_id, node_id, *, lock=False):
    return require_row(conn.execute(
        "SELECT * FROM exploration_nodes WHERE exploration_id = %s AND id = %s"
        + (" FOR UPDATE" if lock else ""),
        (exploration_id, node_id),
    ).fetchone(), "node")


def _node_payload(body):
    payload = {"summary": body.summary, "detail": body.detail}
    if body.kind == "intent":
        payload["tool_key"] = body.tool_key
        payload["arguments"] = body.arguments
        payload["depends_on"] = body.depends_on
    return payload


def log_activity(conn, exploration_id, kind, summary, *, node_id=None, detail="", is_error=False):
    return conn.execute(
        """
        INSERT INTO activity (exploration_id, node_id, kind, summary, detail, is_error)
        VALUES (%s, %s, %s, %s, %s, %s) RETURNING *
        """, (exploration_id, node_id, kind, summary, detail, is_error),
    ).fetchone()


def read_page(conn, table, exploration_id, after_id, limit):
    return conn.execute(
        sql.SQL("SELECT * FROM {} WHERE exploration_id = %s AND id > %s ORDER BY id LIMIT %s").format(
            sql.Identifier(table),
        ), (exploration_id, after_id, limit),
    ).fetchall()


@router.get("", response_model=ExplorationRecord)
def get_exploration(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        return exploration(conn, task_id)


@router.put("/status", dependencies=JSON, response_model=ExplorationRecord)
def update_status(task_id: ResourceID, body: ExplorationStatus, db: DB):
    with db.connect() as conn:
        current = exploration(conn, task_id, lock=True)
        if current["status"] == body.status:
            return current
        row = conn.execute(
            "UPDATE explorations SET status = %s WHERE id = %s RETURNING *", (body.status, current["id"]),
        ).fetchone()
        log_activity(conn, current["id"], "status_changed", f'{current["status"]} → {body.status}')
        return row


@router.get("/nodes", response_model=list[NodeRecord])
def list_nodes(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return read_page(conn, "exploration_nodes", exploration(conn, task_id)["id"], after_id, limit)


@router.get("/nodes/{node_id}", response_model=NodeRecord)
def get_node(task_id: ResourceID, node_id: ResourceID, db: DB):
    with db.connect() as conn:
        return node(conn, exploration(conn, task_id)["id"], node_id)


@router.post("/nodes", status_code=201, dependencies=JSON, response_model=NodeRecord)
def create_node(task_id: ResourceID, body: NodeWrite, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        row = conn.execute(
            """
            INSERT INTO exploration_nodes (
                exploration_id, kind, state, payload, priority, origin, owner,
                blocked_reason, delete_reason, completed_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END) RETURNING *
            """, (exp_id, body.kind, body.state, Jsonb(_node_payload(body)),
                  body.priority, body.origin or "manual", body.owner, body.blocked_reason,
                  body.delete_reason, body.state in FINISHED),
        ).fetchone()
        attach_anchors(conn, row["id"], body.anchor_asset_ids)
        log_activity(conn, exp_id, "node_created", body.summary, node_id=row["id"])
        return row


@router.put("/nodes/{node_id}", dependencies=JSON, response_model=NodeRecord)
def update_node(task_id: ResourceID, node_id: ResourceID, body: NodeWrite, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        current = node(conn, exp_id, node_id, lock=True)
        if current["kind"] != body.kind:
            raise HTTPException(422, "node kind cannot be changed")
        payload = {**current["payload"], **_node_payload(body)}
        if body.kind == "intent":
            previous = current["payload"] or {}
            if "tool_key" not in body.model_fields_set:
                payload["tool_key"] = previous.get("tool_key")
            if "arguments" not in body.model_fields_set:
                payload["arguments"] = previous.get("arguments", {})
            if "depends_on" not in body.model_fields_set:
                payload["depends_on"] = previous.get("depends_on", [])
        update = body.model_dump(
            exclude_unset=True,
            exclude={"summary", "detail", "tool_key", "arguments", "anchor_asset_ids", "depends_on"},
        )
        update["payload"] = Jsonb(payload)
        if current["state"] != body.state and "blocked_reason" not in body.model_fields_set:
            update["blocked_reason"] = None
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = %s").format(sql.Identifier(column)) for column in update
        )
        row = require_row(conn.execute(
            sql.SQL("""
                UPDATE exploration_nodes SET {},
                    content_version = content_version + 1,
                    completed_at = CASE WHEN %s THEN COALESCE(completed_at, now()) END
                WHERE exploration_id = %s AND id = %s RETURNING *
            """).format(assignments), [*update.values(), body.state in FINISHED, exp_id, node_id],
        ).fetchone(), "node")
        attach_anchors(conn, node_id, body.anchor_asset_ids)
        log_activity(conn, exp_id, "node_updated", body.summary, node_id=node_id)
        return row


@router.delete("/nodes/{node_id}", status_code=204)
def delete_node(task_id: ResourceID, node_id: ResourceID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        require_row(conn.execute(
            "DELETE FROM exploration_nodes WHERE exploration_id = %s AND id = %s RETURNING id",
            (exp_id, node_id),
        ).fetchone(), "node")
        log_activity(conn, exp_id, "node_deleted", f"Node {node_id} removed")
    return Response(status_code=204)


@router.get("/edges", response_model=list[EdgeRecord])
def list_edges(task_id: ResourceID, db: DB, offset: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT * FROM exploration_edges WHERE exploration_id = %s
            ORDER BY src_id, rel, dst_id LIMIT %s OFFSET %s
            """, (exploration(conn, task_id)["id"], limit, offset),
        ).fetchall()


@router.put("/edges", dependencies=JSON, response_model=EdgeRecord)
def add_edge(task_id: ResourceID, body: EdgeWrite, db: DB):
    try:
        with db.connect() as conn:
            exp_id = exploration(conn, task_id)["id"]
            endpoints = conn.execute(
                """
                SELECT id FROM exploration_nodes
                WHERE exploration_id = %s AND id = ANY(%s::bigint[])
                ORDER BY id FOR KEY SHARE
                """, (exp_id, [body.src_id, body.dst_id]),
            ).fetchall()
            if len(endpoints) != 2:
                raise HTTPException(404, "edge nodes must belong to this task")
            row = conn.execute(
                """
                INSERT INTO exploration_edges (exploration_id, src_id, dst_id, rel)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING RETURNING *
                """, (exp_id, body.src_id, body.dst_id, body.rel),
            ).fetchone()
            if row is not None:
                return row
            return require_row(conn.execute(
                """
                SELECT * FROM exploration_edges
                WHERE exploration_id = %s AND src_id = %s AND dst_id = %s AND rel = %s
                """, (exp_id, body.src_id, body.dst_id, body.rel),
            ).fetchone(), "edge")
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "edge nodes must belong to this task") from exc


@router.delete("/edges/{src_id}/{rel}/{dst_id}", status_code=204)
def delete_edge(task_id: ResourceID, src_id: ResourceID, dst_id: ResourceID, rel: EdgeKind, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            """
            DELETE FROM exploration_edges WHERE exploration_id = %s AND src_id = %s AND rel = %s AND dst_id = %s
            RETURNING src_id
            """, (exploration(conn, task_id)["id"], src_id, rel, dst_id),
        ).fetchone(), "edge")
    return Response(status_code=204)


@router.get("/nodes/{node_id}/anchors", response_model=list[AnchorRecord])
def list_anchors(task_id: ResourceID, node_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        node(conn, exploration(conn, task_id)["id"], node_id)
        return conn.execute(
            """
            SELECT * FROM exploration_anchors WHERE node_id = %s AND asset_id > %s
            ORDER BY asset_id LIMIT %s
            """, (node_id, after_id, limit),
        ).fetchall()


@router.put("/nodes/{node_id}/anchors/{asset_id}", dependencies=JSON, response_model=AnchorRecord)
def add_anchor(task_id: ResourceID, node_id: ResourceID, asset_id: ResourceID, db: DB):
    try:
        with db.connect() as conn:
            node(conn, exploration(conn, task_id)["id"], node_id)
            return conn.execute(
                """
                INSERT INTO exploration_anchors (node_id, asset_id) VALUES (%s, %s)
                ON CONFLICT (node_id, asset_id) DO UPDATE SET asset_id = EXCLUDED.asset_id
                RETURNING *
                """, (node_id, asset_id),
            ).fetchone()
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "node or asset not found") from exc


@router.delete("/nodes/{node_id}/anchors/{asset_id}", status_code=204)
def delete_anchor(task_id: ResourceID, node_id: ResourceID, asset_id: ResourceID, db: DB):
    with db.connect() as conn:
        node(conn, exploration(conn, task_id)["id"], node_id)
        require_row(conn.execute(
            "DELETE FROM exploration_anchors WHERE node_id = %s AND asset_id = %s RETURNING asset_id",
            (node_id, asset_id),
        ).fetchone(), "anchor")
    return Response(status_code=204)


@router.get("/coverage")
def coverage(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        return conn.execute(
            """
            WITH anchored AS (
                SELECT a.asset_id, count(*) AS node_count
                FROM exploration_anchors a
                JOIN exploration_nodes n ON n.id = a.node_id
                WHERE n.exploration_id = %s AND a.asset_id > %s
                GROUP BY a.asset_id
            ), registered AS (
                SELECT asset_id FROM task_asset_links WHERE task_id = %s AND asset_id > %s
            )
            SELECT COALESCE(r.asset_id, a.asset_id) AS asset_id, asset.type, COALESCE(asset.url, asset.domain, asset.ip, asset.bundle_id, asset.app_name, asset.id::text) AS identifier,
                (r.asset_id IS NOT NULL) AS task_linked,
                COALESCE(a.node_count, 0) AS node_count, (a.asset_id IS NOT NULL) AS covered
            FROM registered r FULL JOIN anchored a USING (asset_id)
            JOIN assets asset ON asset.id = COALESCE(r.asset_id, a.asset_id)
            ORDER BY asset_id LIMIT %s
            """, (exp_id, after_id, task_id, after_id, limit),
        ).fetchall()


@router.get("/constraints")
def list_constraints(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return read_page(conn, "task_constraints", exploration(conn, task_id)["id"], after_id, limit)


@router.post("/constraints", status_code=201, dependencies=JSON)
def create_constraint(task_id: ResourceID, body: ConstraintWrite, db: DB):
    with db.connect() as conn:
        return conn.execute(
            "INSERT INTO task_constraints (exploration_id, kind, text) VALUES (%s, %s, %s) RETURNING *",
            (exploration(conn, task_id)["id"], body.kind, body.text),
        ).fetchone()


@router.put("/constraints/{constraint_id}", dependencies=JSON)
def update_constraint(task_id: ResourceID, constraint_id: ResourceID, body: ConstraintWrite, db: DB):
    with db.connect() as conn:
        return require_row(conn.execute(
            "UPDATE task_constraints SET kind = %s, text = %s WHERE exploration_id = %s AND id = %s RETURNING *",
            (body.kind, body.text, exploration(conn, task_id)["id"], constraint_id),
        ).fetchone(), "constraint")


@router.delete("/constraints/{constraint_id}", status_code=204)
def delete_constraint(task_id: ResourceID, constraint_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "DELETE FROM task_constraints WHERE exploration_id = %s AND id = %s RETURNING id",
            (exploration(conn, task_id)["id"], constraint_id),
        ).fetchone(), "constraint")
    return Response(status_code=204)


@router.get("/activity")
def list_activity(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return read_page(conn, "activity", exploration(conn, task_id)["id"], after_id, limit)


@router.post("/activity", status_code=201, dependencies=JSON)
def record_activity(task_id: ResourceID, body: ActivityWrite, db: DB):
    try:
        with db.connect() as conn:
            return log_activity(conn, exploration(conn, task_id)["id"], "note", body.summary,
                                node_id=body.node_id, detail=body.detail, is_error=body.is_error)
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "activity node must belong to this task") from exc


@router.get("/sessions")
def list_sessions(task_id: ResourceID, db: DB, after_seq: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM main_sessions WHERE exploration_id = %s AND seq > %s ORDER BY seq LIMIT %s",
            (exploration(conn, task_id)["id"], after_seq, limit),
        ).fetchall()


@router.post("/sessions", status_code=201, dependencies=JSON)
def create_session(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id, lock=True)["id"]
        return conn.execute(
            """
            INSERT INTO main_sessions (exploration_id, seq)
            SELECT %s, COALESCE(max(seq), 0) + 1 FROM main_sessions WHERE exploration_id = %s
            RETURNING *
            """, (exp_id, exp_id),
        ).fetchone()

def intent_node(conn, exploration_id, node_id, *, lock=False):
    query = """
        SELECT * FROM exploration_nodes
        WHERE exploration_id = %s AND id = %s AND kind = 'intent'
    """
    if lock:
        query += " FOR UPDATE"
    return require_row(conn.execute(query, (exploration_id, node_id)).fetchone(), "intent")


def attach_anchors(conn, node_id, asset_ids):
    if not asset_ids:
        return
    ids = sorted(set(asset_ids))
    rows = conn.execute(
        "SELECT id FROM assets WHERE id = ANY(%s::bigint[]) ORDER BY id FOR KEY SHARE",
        (ids,),
    ).fetchall()
    if len(rows) != len(ids):
        raise HTTPException(404, "asset not found in this task")
    conn.execute(
        """
        INSERT INTO exploration_anchors (node_id, asset_id)
        SELECT %s, id FROM unnest(%s::bigint[]) AS asset(id)
        ON CONFLICT DO NOTHING
        """, (node_id, ids),
    )


@router.get("/intents")
def list_intents(
    task_id: ResourceID, db: DB, state: IntentState | None = None,
    after_id: Cursor = 0, limit: PageSize = 50,
):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        query = "SELECT * FROM exploration_nodes WHERE exploration_id = %s AND kind = 'intent' AND id > %s"
        params = [exp_id, after_id]
        if state is not None:
            query += " AND state = %s"
            params.append(state)
        return conn.execute(query + " ORDER BY id LIMIT %s", [*params, limit]).fetchall()


@router.get("/intents/{node_id}")
def get_intent(task_id: ResourceID, node_id: ResourceID, db: DB):
    with db.connect() as conn:
        return intent_node(conn, exploration(conn, task_id)["id"], node_id)


@router.post("/intents", status_code=201, dependencies=JSON)
def create_intent(task_id: ResourceID, body: IntentWrite, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        if body.tool_key is not None:
            require_row(conn.execute("SELECT key FROM tools WHERE key = %s", (body.tool_key,)).fetchone(), "tool")
        if body.goal_node_id is not None:
            goal = require_row(conn.execute(
                "SELECT kind FROM exploration_nodes WHERE exploration_id = %s AND id = %s",
                (exp_id, body.goal_node_id),
            ).fetchone(), "goal")
            if goal["kind"] != "goal":
                raise HTTPException(422, "goal_node_id must refer to a goal node")
        payload = {
            "summary": body.summary,
            "detail": body.detail,
            "tool_key": body.tool_key,
            "arguments": body.arguments,
            "goal_node_id": body.goal_node_id,
            "depends_on": body.depends_on,
        }
        row = conn.execute(
            """
            INSERT INTO exploration_nodes (
                exploration_id, kind, state, payload, priority, origin, completed_at
            ) VALUES (%s, 'intent', %s, %s, %s, %s, CASE WHEN %s THEN now() END)
            RETURNING *
            """, (exp_id, body.state, Jsonb(payload), body.priority,
                  body.origin or "planner", body.state in INTENT_FINISHED),
        ).fetchone()
        if body.goal_node_id is not None:
            conn.execute(
                """
                INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
                VALUES (%s, %s, 'spawns', %s)
                ON CONFLICT DO NOTHING
                """, (exp_id, body.goal_node_id, row["id"]),
            )
        attach_anchors(conn, row["id"], body.anchor_asset_ids)
        log_activity(conn, exp_id, "intent_created", body.summary, node_id=row["id"])
        return row


@router.put("/intents/{node_id}", dependencies=JSON)
def update_intent(task_id: ResourceID, node_id: ResourceID, body: IntentUpdate, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        current = intent_node(conn, exp_id, node_id, lock=True)
        fields = body.model_fields_set
        payload = dict(current["payload"])
        if "summary" in fields:
            if body.summary is None:
                raise HTTPException(422, "summary cannot be null")
            payload["summary"] = body.summary
        if "detail" in fields:
            payload["detail"] = body.detail or ""
        if "tool_key" in fields:
            if body.tool_key is not None:
                require_row(conn.execute("SELECT key FROM tools WHERE key = %s", (body.tool_key,)).fetchone(), "tool")
            payload["tool_key"] = body.tool_key
        if "arguments" in fields:
            payload["arguments"] = body.arguments or {}
        if "depends_on" in fields:
            payload["depends_on"] = body.depends_on or []
        update = {"payload": Jsonb(payload)}
        for column in ("state", "priority", "blocked_reason", "delete_reason"):
            if column in fields:
                value = getattr(body, column)
                if value is None and column in ("state", "priority"):
                    raise HTTPException(422, f"{column} cannot be null")
                update[column] = value
        state = update.get("state", current["state"])
        assignments = []
        values = []
        for column, value in update.items():
            if column == "completed_at":
                continue
            assignments.append(sql.SQL("{} = %s").format(sql.Identifier(column)))
            values.append(value)
        assignments.append(
            sql.SQL("completed_at = CASE WHEN %s THEN COALESCE(completed_at, now()) ELSE NULL END")
        )
        values.append(state in INTENT_FINISHED)
        row = conn.execute(
            sql.SQL("UPDATE exploration_nodes SET {} WHERE id = %s RETURNING *").format(
                sql.SQL(", ").join(assignments),
            ), [*values, node_id],
        ).fetchone()
        log_activity(conn, exp_id, "intent_updated", payload.get("summary", ""), node_id=node_id)
        return row


@router.get("/results")
def list_results(
    task_id: ResourceID, db: DB,
    node_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    intent_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    after_id: Cursor = 0, limit: PageSize = 50,
):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        query = "SELECT * FROM tool_usage WHERE exploration_id = %s AND id > %s"
        params = [exp_id, after_id]
        if node_id is not None:
            query += " AND node_id = %s"
            params.append(node_id)
        if intent_id is not None:
            query += " AND intent_id = %s"
            params.append(intent_id)
        return conn.execute(query + " ORDER BY id LIMIT %s", [*params, limit]).fetchall()


@router.get("/graph", response_model=GraphSnapshot)
def exploration_graph(task_id: ResourceID, db: DB):
    """Return the task graph and asset anchors from the native graph tables."""
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        current = exploration(conn, task_id)
        nodes = conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s ORDER BY id", (current["id"],),
        ).fetchall()
        edges = conn.execute(
            """
            SELECT * FROM exploration_edges WHERE exploration_id = %s
            ORDER BY src_id, rel, dst_id
            """, (current["id"],),
        ).fetchall()
        anchors = conn.execute(
            """
            SELECT a.node_id, a.asset_id, r.type,
                COALESCE(r.url, r.domain, r.ip, r.bundle_id, r.app_name, r.id::text) AS identifier
            FROM exploration_anchors a
            JOIN exploration_nodes n ON n.id = a.node_id
            JOIN assets r ON r.id = a.asset_id
            WHERE n.exploration_id = %s
            ORDER BY a.node_id, a.asset_id
            """, (current["id"],),
        ).fetchall()
        return {"exploration": current, "nodes": nodes, "edges": edges, "anchors": anchors}


@router.get("/nodes/{node_id}/evidence")
def list_node_evidence(
    task_id: ResourceID, node_id: ResourceID, db: DB,
    after_snapshot: str | None = None, limit: PageSize = 50,
):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        node(conn, exp_id, node_id)
        return conn.execute(
            """
            SELECT e.node_id, e.snapshot_id, s.url, s.method, s.status, s.captured_at, e.created_at
            FROM exploration_evidence_refs e
            JOIN traffic_evidence_snapshots s ON s.id = e.snapshot_id
            WHERE e.node_id = %s AND e.snapshot_id > %s
            ORDER BY e.snapshot_id LIMIT %s
            """, (node_id, after_snapshot or "", limit),
        ).fetchall()


@router.put("/nodes/{node_id}/evidence/{snapshot_id}", dependencies=JSON)
def attach_node_evidence(task_id: ResourceID, node_id: ResourceID, snapshot_id: SnapshotID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        node(conn, exp_id, node_id)
        require_row(conn.execute(
            "SELECT 1 FROM task_evidence_snapshots WHERE task_id = %s AND snapshot_id = %s",
            (task_id, snapshot_id),
        ).fetchone(), "evidence")
        return conn.execute(
            """
            INSERT INTO exploration_evidence_refs (node_id, task_id, snapshot_id)
            VALUES (%s, %s, %s)
            ON CONFLICT (node_id, snapshot_id) DO UPDATE SET task_id = EXCLUDED.task_id
            RETURNING *
            """, (node_id, task_id, snapshot_id),
        ).fetchone()


@router.delete("/nodes/{node_id}/evidence/{snapshot_id}", status_code=204)
def detach_node_evidence(task_id: ResourceID, node_id: ResourceID, snapshot_id: SnapshotID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        node(conn, exp_id, node_id)
        require_row(conn.execute(
            """
            DELETE FROM exploration_evidence_refs WHERE node_id = %s AND snapshot_id = %s
            RETURNING snapshot_id
            """, (node_id, snapshot_id),
        ).fetchone(), "evidence reference")
    return Response(status_code=204)
@router.post("/intents/{node_id}/claim", dependencies=JSON)
def claim_intent(task_id: ResourceID, node_id: ResourceID, body: IntentClaim, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        current = intent_node(conn, exp_id, node_id, lock=True)
        if current["state"] not in ("open", "paused"):
            raise HTTPException(409, "intent is not claimable")
        token = uuid4().hex
        row = conn.execute(
            """
            UPDATE exploration_nodes SET state = 'running', owner = %s,
                unclaim_token = %s, last_heartbeat_at = now(),
                content_version = content_version + 1
            WHERE id = %s RETURNING *
            """, (body.owner, token, node_id),
        ).fetchone()
        log_activity(conn, exp_id, "intent_claimed", f"Claimed by {body.owner}", node_id=node_id)
        return {**row, "claim_token": token}


@router.post("/intents/{node_id}/heartbeat", dependencies=JSON)
def heartbeat_intent(task_id: ResourceID, node_id: ResourceID, body: IntentHeartbeat, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        intent_node(conn, exp_id, node_id)
        row = conn.execute(
            """
            UPDATE exploration_nodes SET last_heartbeat_at = now(),
                content_version = content_version + 1
            WHERE id = %s AND kind = 'intent' AND state = 'running' AND unclaim_token = %s
            RETURNING *
            """, (node_id, body.token),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "intent claim token is not active")
        return row


@router.post("/intents/{node_id}/settle", dependencies=JSON)
def settle_intent(task_id: ResourceID, node_id: ResourceID, body: IntentSettle, db: DB):
    if body.state not in INTENT_FINISHED:
        raise HTTPException(422, "settle state must be terminal")
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        intent_node(conn, exp_id, node_id)
        row = conn.execute(
            """
            UPDATE exploration_nodes SET state = %s, unclaim_token = NULL,
                last_heartbeat_at = NULL, completed_at = COALESCE(completed_at, now()),
                blocked_reason = CASE WHEN %s = 'blocked' THEN %s ELSE blocked_reason END,
                delete_reason = CASE WHEN %s = 'deleted' THEN %s ELSE delete_reason END,
                content_version = content_version + 1
            WHERE id = %s AND kind = 'intent' AND unclaim_token = %s
            RETURNING *
            """, (body.state, body.state, body.reason, body.state, body.reason, node_id, body.token),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "intent claim token is not active")
        log_activity(conn, exp_id, "intent_settled", f"Intent {body.state}", node_id=node_id)
        return row