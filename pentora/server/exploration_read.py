"""ARTEX-shaped read API for exploration graphs and paged node records."""

from fastapi import APIRouter, Depends, HTTPException, Request

from pentora.server.api import DB, MAX_ID, ResourceID, require_json
from pentora.tasks.models import rfc3339
from pentora.graphs.common import RequestBody
from pentora.graphs.exploration.models import AssetNodeReferences
from pentora.graphs.exploration.queries import LOCAL_EDGES

router = APIRouter(prefix="/api", tags=["Exploration Graph"])
INHERITED_INTENT_STATES = {"done", "blocked", "exhausted", "stopped"}


def find_task(conn, task):
    try:
        task_id = int(task)
    except ValueError:
        return None
    if not 0 < task_id <= MAX_ID:
        return None
    return conn.execute(
        "SELECT id, exploration_id FROM tasks WHERE id = %s AND deleted_at IS NULL",
        (task_id,),
    ).fetchone()


def task_exploration(conn, request, task):
    if task not in ("", "active"):
        return find_task(conn, task)
    active = getattr(request.app.state, "active_task_id", None)
    if active is not None and (row := find_task(conn, active)) is not None:
        return row
    return conn.execute(
        "SELECT id, exploration_id FROM tasks WHERE deleted_at IS NULL ORDER BY id DESC LIMIT 1",
    ).fetchone()


class ActiveTaskWrite(RequestBody):
    id: str


@router.post("/active", dependencies=[Depends(require_json)])
def select_active_task(body: ActiveTaskWrite, request: Request, db: DB):
    with db.connect() as conn:
        row = find_task(conn, body.id)
        if row is None:
            raise HTTPException(404, "task not found")
    request.app.state.active_task_id = row["id"]
    return {"active": str(row["id"])}


def node_dto(node, source_id=None):
    result = {
        "id": str(node["id"]),
        "type": node["kind"],
        "payload": node["payload_json"],
        "priority": node["priority"],
        "state": node["state"],
        "origin": node["origin"] or "",
        "ts": rfc3339(node["created_at"]),
    }
    if node["delete_reason"]:
        result["delete_reason"] = node["delete_reason"]
    if source_id is not None:
        result.update(source_task_id=str(source_id), inherited=True)
    return result


def edge_dto(edge):
    return {"src": str(edge["src_id"]), "dst": str(edge["dst_id"]), "rel": edge["rel"]}


def snapshot(conn, exploration_id):
    nodes = conn.execute(
        "SELECT *, payload::text AS payload_json FROM exploration_nodes WHERE exploration_id = %s ORDER BY id LIMIT 2000",
        (exploration_id,),
    ).fetchall()
    edges = conn.execute(
        "SELECT e.src_id, e.dst_id, e.rel " + LOCAL_EDGES
        + " ORDER BY e.src_id, e.rel, e.dst_id LIMIT 5000",
        (exploration_id,),
    ).fetchall()
    return nodes, edges


@router.get("/exploration/graph")
def graph(request: Request, db: DB, task: str = ""):
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        current = task_exploration(conn, request, task)
        if current is None:
            return {"nodes": [], "edges": []}
        nodes, edges = snapshot(conn, current["exploration_id"])
        result_nodes = [node_dto(node) for node in nodes]
        result_edges = [edge_dto(edge) for edge in edges]
        sources = conn.execute(
            """
            SELECT source.id, source.exploration_id FROM task_relations relation
            JOIN tasks source ON source.id = relation.source_task_id AND source.deleted_at IS NULL
            WHERE relation.task_id = %s ORDER BY relation.created_at, source.id
            """,
            (current["id"],),
        ).fetchall()
        for source in sources:
            nodes, edges = snapshot(conn, source["exploration_id"])
            visible = {
                node["id"]: node for node in nodes
                if node["kind"] != "intent" or node["state"] in INHERITED_INTENT_STATES
            }
            result_nodes.extend(node_dto(node, source["id"]) for node in visible.values())
            result_edges.extend(
                edge_dto(edge) for edge in edges
                if edge["src_id"] in visible and edge["dst_id"] in visible
            )
        return {"nodes": result_nodes, "edges": result_edges}


@router.get("/exploration/nodes")
def nodes_page(
    request: Request, db: DB, task: str = "", page: int = 1, size: int = 20,
    kind: str = "", state: str = "", q: str = "", order: str = "",
):
    page = max(1, min(page, MAX_ID))
    size = 20 if size <= 0 else min(size, 200)
    result = {"items": [], "total": 0, "page": page, "size": size, "edges": [], "refs": {}}
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        current = task_exploration(conn, request, task)
        if current is None:
            return result
        exploration_id = current["exploration_id"]
        conditions = ["exploration_id = %s"]
        args = [exploration_id]
        for column, csv in (("kind", kind), ("state", state)):
            values = [value.strip() for value in csv.split(",") if value.strip()]
            if values:
                conditions.append(f"{column} = ANY(%s)")
                args.append(values)
        if q := q.strip():
            matches = ["payload::text ILIKE %s", "COALESCE(origin, '') ILIKE %s"]
            args.extend([f"%{q}%"] * 2)
            try:
                node_id = int(q.removeprefix("#"))
            except ValueError:
                node_id = None
            if node_id is not None and 0 < node_id <= MAX_ID:
                matches.append("id = %s")
                args.append(node_id)
            conditions.append("(" + " OR ".join(matches) + ")")
        where = " WHERE " + " AND ".join(conditions)
        result["total"] = conn.execute(
            "SELECT count(*) AS total FROM exploration_nodes" + where, args,
        ).fetchone()["total"]
        offset = (page - 1) * size
        result["assets"] = {}
        if offset >= result["total"]:
            return result
        direction = "ASC" if order == "asc" else "DESC"
        items = conn.execute(
            "SELECT *, payload::text AS payload_json FROM exploration_nodes" + where + f" ORDER BY id {direction} LIMIT %s OFFSET %s",
            [*args, size, offset],
        ).fetchall()
        ids = {node["id"] for node in items}
        edges = conn.execute(
            "SELECT e.src_id, e.dst_id, e.rel " + LOCAL_EDGES
            + " AND (e.src_id = ANY(%s::bigint[]) OR e.dst_id = ANY(%s::bigint[]))"
            + " ORDER BY e.src_id, e.rel, e.dst_id",
            (exploration_id, list(ids), list(ids)),
        ).fetchall()
        neighbours = {edge[key] for edge in edges for key in ("src_id", "dst_id")} - ids
        refs = conn.execute(
            "SELECT *, payload::text AS payload_json FROM exploration_nodes WHERE exploration_id = %s AND id = ANY(%s::bigint[])",
            (exploration_id, list(neighbours)),
        ).fetchall()
        anchors = conn.execute(
            """
            SELECT ea.node_id, a.id, a.type,
                   COALESCE(
                       CASE WHEN NULLIF(a.url, '') IS NOT NULL
                            THEN concat_ws(' ', NULLIF(a.method, ''), a.url) END,
                       CASE WHEN NULLIF(a.domain, '') IS NOT NULL
                            THEN concat_ws(':', a.domain, a.port) END,
                       CASE WHEN NULLIF(a.ip, '') IS NOT NULL THEN
                           CASE WHEN a.port IS NULL THEN a.ip
                                WHEN strpos(a.ip, ':') > 0 THEN '[' || a.ip || ']:' || a.port
                                ELSE a.ip || ':' || a.port END END,
                       NULLIF(a.app_name, ''), NULLIF(a.bundle_id, ''),
                       NULLIF(a.service_name, ''), NULLIF(a.root_domain, ''), '#' || a.id
                   ) AS label
            FROM exploration_anchors ea JOIN assets a ON a.id = ea.asset_id
            WHERE ea.node_id = ANY(%s::bigint[])
            ORDER BY ea.node_id, a.id
            """, (list(ids | neighbours),),
        ).fetchall()
        for anchor in anchors:
            result["assets"].setdefault(str(anchor["node_id"]), []).append(
                {"id": str(anchor["id"]), "type": anchor["type"], "label": anchor["label"]},
            )
    result["items"] = [node_dto(node) for node in items]
    result["edges"] = [edge_dto(edge) for edge in edges]
    result["refs"] = {str(node["id"]): node_dto(node) for node in refs}
    return result


@router.get("/tasks/{task_id}/asset-refs", response_model=AssetNodeReferences, response_model_exclude_none=True)
def asset_references(task_id: ResourceID, db: DB, asset_id: str = ""):
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        current = find_task(conn, str(task_id))
        if current is None:
            raise HTTPException(404, "task not found")
        try:
            asset_key = int(asset_id)
        except ValueError:
            raise HTTPException(400, "asset_id required") from None
        if not 0 < asset_key <= MAX_ID:
            raise HTTPException(400, "asset_id required")
        rows = conn.execute(
            """
            WITH context AS (
                SELECT %(exploration_id)s::bigint AS exploration_id, NULL::bigint AS source_task_id
                UNION ALL
                SELECT source.exploration_id, source.id
                FROM task_relations relation
                JOIN tasks source ON source.id = relation.source_task_id AND source.deleted_at IS NULL
                WHERE relation.task_id = %(task_id)s
            )
            SELECT n.id, n.kind, n.state, n.payload, context.source_task_id
            FROM exploration_anchors anchor
            JOIN exploration_nodes n ON n.id = anchor.node_id
            JOIN context ON context.exploration_id = n.exploration_id
            WHERE anchor.asset_id = %(asset_id)s AND n.kind IN ('intent', 'fact', 'finding')
              AND (context.source_task_id IS NULL OR n.kind <> 'intent'
                   OR n.state = ANY(%(inherited_states)s))
            ORDER BY n.id DESC
            """, {
                "exploration_id": current["exploration_id"], "task_id": task_id, "asset_id": asset_key,
                "inherited_states": sorted(INHERITED_INTENT_STATES),
            },
        ).fetchall()
    references = {"intents": [], "facts": [], "findings": []}
    for row in rows:
        payload = row.pop("payload")
        row["summary"] = next(
            (payload[key] for key in ("summary", "text")
             if isinstance(payload, dict) and isinstance(payload.get(key), str) and payload[key].strip()),
            "",
        )
        if row["source_task_id"] is not None:
            row["source_task_id"] = str(row["source_task_id"])
            row["inherited"] = True
        references[row["kind"] + "s"].append(row)
    return references
