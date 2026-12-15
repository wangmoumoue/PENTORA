"""Task-scoped API for manual exploration records and asset coverage."""

from fastapi import APIRouter, Depends, HTTPException, Response
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.exploration.models import (
    ActivityWrite,
    AnchorRecord,
    ConstraintWrite,
    EdgeKind,
    EdgeRecord,
    EdgeWrite,
    ExplorationRecord,
    ExplorationStatus,
    GraphSnapshot,
    NodePatch,
    NodeRecord,
    STATES_BY_KIND,
    NodeWrite,
)

from pentora.graphs.exploration.queries import LOCAL_EDGES

router = APIRouter(prefix="/api/tasks/{task_id}/exploration", tags=["Exploration Graph"])
JSON = [Depends(require_json)]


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
    if body.state == "origin":
        raise HTTPException(422, "the task origin fact is created with the task")
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        row = conn.execute(
            """
            INSERT INTO exploration_nodes (exploration_id, kind, state, payload, priority, origin)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING *
            """,
            (exp_id, body.kind, body.state, Jsonb(body.payload), body.priority, body.origin),
        ).fetchone()
        attach_anchors(conn, row["id"], body.anchor_asset_ids)
        return row


@router.patch("/nodes/{node_id}", dependencies=JSON, response_model=NodeRecord)
def update_node(task_id: ResourceID, node_id: ResourceID, body: NodePatch, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        current = node(conn, exp_id, node_id, lock=True)
        assignments = []
        values = []
        if body.state is not None:
            if body.state not in STATES_BY_KIND[current["kind"]]:
                raise HTTPException(422, "state is incompatible with node kind")
            if (current["state"] == "origin") != (body.state == "origin"):
                raise HTTPException(409, "the task origin fact cannot change state")
            assignments.extend(["state = %s", "blocked_reason = NULL"])
            values.append(body.state)
        if body.payload is not None:
            assignments.append("payload = %s")
            values.append(Jsonb(body.payload))
        if assignments:
            current = conn.execute(
                "UPDATE exploration_nodes SET " + ", ".join(assignments)
                + ", content_version = content_version + 1 WHERE exploration_id = %s AND id = %s RETURNING *",
                [*values, exp_id, node_id],
            ).fetchone()
        attach_anchors(conn, node_id, body.anchor_asset_ids)
        return current


@router.delete("/nodes/{node_id}", status_code=204)
def delete_node(task_id: ResourceID, node_id: ResourceID, db: DB):
    with db.connect() as conn:
        exp_id = exploration(conn, task_id)["id"]
        current = node(conn, exp_id, node_id, lock=True)
        if current["state"] == "origin":
            raise HTTPException(409, "the task origin fact cannot be deleted")
        conn.execute("DELETE FROM exploration_nodes WHERE exploration_id = %s AND id = %s", (exp_id, node_id))
    return Response(status_code=204)


@router.get("/edges", response_model=list[EdgeRecord])
def list_edges(task_id: ResourceID, db: DB, offset: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return conn.execute(
            "SELECT e.* " + LOCAL_EDGES + " ORDER BY e.src_id, e.rel, e.dst_id LIMIT %s OFFSET %s",
            (exploration(conn, task_id)["id"], limit, offset),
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
            attach_anchors(conn, node_id, [asset_id])
            return {"node_id": node_id, "asset_id": asset_id}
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
            exp_id = exploration(conn, task_id)["id"]
            if body.node_id is not None:
                node(conn, exp_id, body.node_id)
            return log_activity(conn, exp_id, "note", body.summary,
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
            "SELECT e.* " + LOCAL_EDGES + " ORDER BY e.src_id, e.rel, e.dst_id",
            (current["id"],),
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
