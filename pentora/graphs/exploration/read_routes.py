"""ARTEX-shaped read API for exploration graphs and paged node records."""

import json

from fastapi import APIRouter

from ...api import DB, MAX_ID

router = APIRouter(prefix="/api/exploration", tags=["Exploration Graph"])
INHERITED_INTENT_STATES = {"done", "blocked", "exhausted", "stopped"}


def task_exploration(conn, task):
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


def node_dto(node, source_id=None):
    result = {
        "id": str(node["id"]),
        "type": node["kind"],
        "payload": json.dumps(node["payload"], ensure_ascii=False, separators=(",", ":")),
        "priority": node["priority"],
        "state": node["state"],
        "origin": node["origin"] or "",
        "ts": node["created_at"].isoformat(timespec="seconds").removesuffix("+00:00")
        + ("Z" if node["created_at"].utcoffset().total_seconds() == 0 else ""),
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
        "SELECT * FROM exploration_nodes WHERE exploration_id = %s ORDER BY id LIMIT 2000",
        (exploration_id,),
    ).fetchall()
    edges = conn.execute(
        """SELECT src_id, dst_id, rel FROM exploration_edges WHERE exploration_id = %s
           ORDER BY src_id, rel, dst_id LIMIT 5000""",
        (exploration_id,),
    ).fetchall()
    return nodes, edges


@router.get("/graph")
def graph(db: DB, task: str = ""):
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        current = task_exploration(conn, task)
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


@router.get("/nodes")
def nodes_page(
    db: DB, task: str = "", page: int = 1, size: int = 20,
    kind: str = "", state: str = "", q: str = "", order: str = "",
):
    page = max(1, min(page, MAX_ID))
    size = 20 if size <= 0 else min(size, 200)
    result = {"items": [], "total": 0, "page": page, "size": size, "edges": [], "refs": {}}
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        current = task_exploration(conn, task)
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
        if offset >= result["total"]:
            return result
        direction = "ASC" if order == "asc" else "DESC"
        items = conn.execute(
            "SELECT * FROM exploration_nodes" + where + f" ORDER BY id {direction} LIMIT %s OFFSET %s",
            [*args, size, offset],
        ).fetchall()
        ids = {node["id"] for node in items}
        edges = conn.execute(
            """
            SELECT src_id, dst_id, rel FROM exploration_edges WHERE exploration_id = %s
              AND (src_id = ANY(%s::bigint[]) OR dst_id = ANY(%s::bigint[]))
            ORDER BY src_id, rel, dst_id
            """, (exploration_id, list(ids), list(ids)),
        ).fetchall()
        neighbours = {edge[key] for edge in edges for key in ("src_id", "dst_id")} - ids
        refs = conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s AND id = ANY(%s::bigint[])",
            (exploration_id, list(neighbours)),
        ).fetchall()
    result["items"] = [node_dto(node) for node in items]
    result["edges"] = [edge_dto(edge) for edge in edges]
    result["refs"] = {str(node["id"]): node_dto(node) for node in refs}
    return result
