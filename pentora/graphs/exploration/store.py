"""探索图持久化。所有方法只使用调用方传入的连接。"""

from psycopg import sql
from psycopg.types.json import Jsonb

from ...tasks.lifecycle import TaskNotFound
from ...timestamps import rfc3339
from ..asset.models import public_label
from ..common import MAX_ID
from .queries import LOCAL_EDGES


def require_row(row, resource):
    if row is None:
        raise TaskNotFound(f"{resource} not found in this task")
    return row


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


class ExplorationStore:
    """无连接状态，可在多个请求间复用。"""

    def exploration(self, conn, task_id, *, lock=False):
        query = """
            SELECT e.* FROM explorations e
            JOIN tasks t ON t.exploration_id = e.id
            WHERE t.id = %s AND t.deleted_at IS NULL
        """
        if lock:
            query += " FOR UPDATE OF e"
        return require_row(conn.execute(query, (task_id,)).fetchone(), "exploration")

    def node(self, conn, exploration_id, node_id, *, lock=False):
        return require_row(conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s AND id = %s"
            + (" FOR UPDATE" if lock else ""),
            (exploration_id, node_id),
        ).fetchone(), "node")

    def log_activity(self, conn, exploration_id, kind, summary, *, node_id=None, detail="", is_error=False, metadata=None):
        return conn.execute(
            """
            INSERT INTO activity (exploration_id, node_id, kind, summary, detail, is_error, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *
            """, (exploration_id, node_id, kind, summary, detail, is_error, Jsonb(metadata or {})),
        ).fetchone()

    def read_page(self, conn, table, exploration_id, after_id, limit):
        return conn.execute(
            sql.SQL("SELECT * FROM {} WHERE exploration_id = %s AND id > %s ORDER BY id LIMIT %s").format(
                sql.Identifier(table),
            ), (exploration_id, after_id, limit),
        ).fetchall()

    def attach_anchors(self, conn, node_id, asset_ids):
        if not asset_ids:
            return
        ids = sorted(set(asset_ids))
        rows = conn.execute(
            "SELECT id FROM assets WHERE id = ANY(%s::bigint[]) ORDER BY id FOR KEY SHARE",
            (ids,),
        ).fetchall()
        if len(rows) != len(ids):
            raise TaskNotFound("asset not found")
        conn.execute(
            """
            INSERT INTO exploration_anchors (node_id, asset_id)
            SELECT %s, id FROM unnest(%s::bigint[]) AS asset(id)
            ON CONFLICT DO NOTHING
            """, (node_id, ids),
        )

    def initialize(self, conn, goal, description):
        return conn.execute(
            "INSERT INTO explorations(description, goal) VALUES (%s,%s) RETURNING id",
            (description, goal),
        ).fetchone()["id"]

    def insert_node(self, conn, exp, kind, state, payload, *, priority=0, origin=None,
                    blocked_reason=None, complete=False):
        return conn.execute(
            """INSERT INTO exploration_nodes
               (exploration_id, kind, state, payload, priority, origin, blocked_reason, completed_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END) RETURNING *""",
            (exp, kind, state, Jsonb(payload), priority, origin, blocked_reason, complete),
        ).fetchone()

    def update_node(self, conn, node_id, state, payload, reason, complete):
        # 在已锁定的行上按 JSONB 类型比较，未变化时不触发更新或版本递增。
        return conn.execute(
            """UPDATE exploration_nodes
               SET state=%(state)s, payload=%(payload)s, blocked_reason=%(reason)s,
                   completed_at=CASE WHEN %(complete)s THEN COALESCE(completed_at, now()) END,
                   content_version=content_version+1
               WHERE id=%(id)s AND (state, payload, blocked_reason)
                   IS DISTINCT FROM (%(state)s, %(payload)s, %(reason)s)
               RETURNING *""",
            {"id": node_id, "state": state, "payload": Jsonb(payload), "reason": reason, "complete": complete},
        ).fetchone()

    def referenced(self, conn, node_id):
        return conn.execute(
            """SELECT 1 FROM activity WHERE node_id=%s
               UNION ALL SELECT 1 FROM findings WHERE node_id=%s
               UNION ALL SELECT 1 FROM task_asset_links WHERE source_node_id=%s
               UNION ALL SELECT 1 FROM exploration_anchors WHERE node_id=%s LIMIT 1""",
            (node_id,) * 4,
        ).fetchone() is not None

    def delete_node(self, conn, node_id):
        conn.execute("DELETE FROM exploration_nodes WHERE id=%s", (node_id,))

    def goal_batch(self, conn, exp):
        # 任务行已独占，顺序读取根、目标和内部活动。多取一行用于拒绝异常历史。
        roots = conn.execute(
            """SELECT id FROM exploration_nodes WHERE exploration_id=%s AND kind='fact'
               AND state='origin' ORDER BY id LIMIT 2 FOR SHARE""", (exp,),
        ).fetchall()
        goals = conn.execute(
            """SELECT id,state,origin,content_version,payload FROM exploration_nodes
               WHERE exploration_id=%s AND kind='goal' ORDER BY id LIMIT 9 FOR SHARE""", (exp,),
        ).fetchall()
        receipts = conn.execute(
            """SELECT metadata FROM activity WHERE exploration_id=%s AND kind='goals_initialized'
               ORDER BY id LIMIT 2""", (exp,),
        ).fetchall()
        return roots, goals, receipts

    def spawned_goals(self, conn, exp, root, ids):
        rows = conn.execute(
            """SELECT dst_id FROM exploration_edges WHERE exploration_id=%s AND src_id=%s
               AND rel='spawns' AND dst_id=ANY(%s) ORDER BY dst_id FOR SHARE""", (exp, root, ids),
        )
        return [r["dst_id"] for r in rows]

    def spawn_goal(self, conn, exp, goal_id):
        conn.execute(
            """INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
               SELECT exploration_id,id,'spawns',%s FROM exploration_nodes
               WHERE exploration_id=%s AND kind='fact' AND state='origin'
               ORDER BY id LIMIT 1 ON CONFLICT DO NOTHING""", (goal_id, exp),
        )

    def goals(self, conn, exp):
        return conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id=%s AND kind='goal' ORDER BY id DESC LIMIT 10000",
            (exp,),
        ).fetchall()

    def status(self, conn, exp, status):
        return conn.execute(
            "UPDATE explorations SET status=%s WHERE id=%s RETURNING *", (status, exp),
        ).fetchone()

    def initial_constraint(self, conn, exp, rule):
        conn.execute(
            "INSERT INTO task_constraints(exploration_id,kind,text,origin) VALUES (%s,%s,%s,'operator')",
            (exp, rule.kind, rule.text),
        )

    def find_task(self, conn, task):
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

    def snapshot(self, conn, exploration_id):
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

    def latest(self, conn):
        return conn.execute(
            "SELECT id, exploration_id FROM tasks WHERE deleted_at IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def graph(self, conn, current, inherited_states):
        nodes, edges = self.snapshot(conn, current["exploration_id"])
        result_nodes = [node_dto(node) for node in nodes]
        # 节点截断后，不返回端点在快照以外的悬空边。
        local = {node["id"] for node in nodes}
        result_edges = [edge_dto(edge) for edge in edges if edge["src_id"] in local and edge["dst_id"] in local]
        sources = conn.execute(
            """
            SELECT source.id, source.exploration_id FROM task_relations relation
            JOIN tasks source ON source.id = relation.source_task_id AND source.deleted_at IS NULL
            WHERE relation.task_id = %s ORDER BY relation.created_at, source.id
            """,
            (current["id"],),
        ).fetchall()
        for source in sources:
            nodes, edges = self.snapshot(conn, source["exploration_id"])
            visible = {
                node["id"]: node for node in nodes
                if node["kind"] != "intent" or node["state"] in inherited_states
            }
            result_nodes.extend(node_dto(node, source["id"]) for node in visible.values())
            result_edges.extend(
                edge_dto(edge) for edge in edges
                if edge["src_id"] in visible and edge["dst_id"] in visible
            )
        return {"nodes": result_nodes, "edges": result_edges}

    def nodes_page(self, conn, current, page, size, kind, state, q, order):
        result = {"items": [], "total": 0, "page": page, "size": size, "edges": [], "refs": {}}
        exploration_id = current["exploration_id"]
        conditions = ["exploration_id = %s"]
        args = [exploration_id]
        for column, values in (("kind", kind), ("state", state)):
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
                {"id": str(anchor["id"]), "type": anchor["type"], "label": public_label(anchor["label"])},
            )
        result["items"] = [node_dto(node) for node in items]
        result["edges"] = [edge_dto(edge) for edge in edges]
        result["refs"] = {str(node["id"]): node_dto(node) for node in refs}
        return result

    def asset_references(self, conn, current, asset_key, inherited_states):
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
                "exploration_id": current["exploration_id"], "task_id": current["id"], "asset_id": asset_key,
                "inherited_states": sorted(inherited_states),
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

    def add_edge(self, conn, exp_id, body):
        endpoints = conn.execute(
            """
            SELECT id FROM exploration_nodes
            WHERE exploration_id = %s AND id = ANY(%s::bigint[])
            ORDER BY id FOR KEY SHARE
            """, (exp_id, [body.src_id, body.dst_id]),
        ).fetchall()
        if len(endpoints) != 2:
            raise TaskNotFound("edge nodes must belong to this task")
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

    def delete_edge(self, conn, exp_id, src_id, dst_id, rel):
        require_row(conn.execute(
            """
            DELETE FROM exploration_edges WHERE exploration_id = %s AND src_id = %s AND rel = %s AND dst_id = %s
            RETURNING src_id
            """, (exp_id, src_id, rel, dst_id),
        ).fetchone(), "edge")

    def list_edges(self, conn, exp_id, offset, limit):
        return conn.execute(
            "SELECT e.* " + LOCAL_EDGES + " ORDER BY e.src_id, e.rel, e.dst_id LIMIT %s OFFSET %s",
            (exp_id, limit, offset),
        ).fetchall()

    def list_anchors(self, conn, node_id, after_id, limit):
        return conn.execute(
            """
            SELECT * FROM exploration_anchors WHERE node_id = %s AND asset_id > %s
            ORDER BY asset_id LIMIT %s
            """, (node_id, after_id, limit),
        ).fetchall()

    def delete_anchor(self, conn, node_id, asset_id):
        require_row(conn.execute(
            "DELETE FROM exploration_anchors WHERE node_id = %s AND asset_id = %s RETURNING asset_id",
            (node_id, asset_id),
        ).fetchone(), "anchor")

    def coverage(self, conn, exp_id, task_id, after_id, limit):
        rows = conn.execute(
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
        for row in rows:
            row["identifier"] = public_label(row["identifier"])
        return rows

    def create_constraint(self, conn, exp_id, body):
        return conn.execute(
            "INSERT INTO task_constraints (exploration_id, kind, text) VALUES (%s, %s, %s) RETURNING *",
            (exp_id, body.kind, body.text),
        ).fetchone()

    def update_constraint(self, conn, exp_id, constraint_id, body):
        return require_row(conn.execute(
            "UPDATE task_constraints SET kind = %s, text = %s WHERE exploration_id = %s AND id = %s RETURNING *",
            (body.kind, body.text, exp_id, constraint_id),
        ).fetchone(), "constraint")

    def delete_constraint(self, conn, exp_id, constraint_id):
        require_row(conn.execute(
            "DELETE FROM task_constraints WHERE exploration_id = %s AND id = %s RETURNING id",
            (exp_id, constraint_id),
        ).fetchone(), "constraint")

    def list_sessions(self, conn, exp_id, after_seq, limit):
        return conn.execute(
            "SELECT * FROM main_sessions WHERE exploration_id = %s AND seq > %s ORDER BY seq LIMIT %s",
            (exp_id, after_seq, limit),
        ).fetchall()

    def create_session(self, conn, exp_id):
        return conn.execute(
            """
            INSERT INTO main_sessions (exploration_id, seq)
            SELECT %s, COALESCE(max(seq), 0) + 1 FROM main_sessions WHERE exploration_id = %s
            RETURNING *
            """, (exp_id, exp_id),
        ).fetchone()

    def exploration_graph(self, conn, exp_id):
        nodes = conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s ORDER BY id", (exp_id,),
        ).fetchall()
        edges = conn.execute(
            "SELECT e.* " + LOCAL_EDGES + " ORDER BY e.src_id, e.rel, e.dst_id",
            (exp_id,),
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
            """, (exp_id,),
        ).fetchall()
        for row in anchors:
            row["identifier"] = public_label(row["identifier"])
        return {"nodes": nodes, "edges": edges, "anchors": anchors}

    def finding(self, conn, task_id, finding_id):
        return require_row(conn.execute(
            "SELECT * FROM findings WHERE task_id=%s AND id=%s FOR UPDATE",
            (task_id, finding_id),
        ).fetchone(), "finding")

    def bind_finding(self, conn, finding_id, node_id):
        conn.execute("UPDATE findings SET node_id=%s WHERE id=%s", (node_id, finding_id))

    def evidence_binding(self, conn, task_id, finding_id, binding_id):
        return require_row(conn.execute(
            """SELECT b.id, b.snapshot_id FROM finding_traffic_bindings b
               JOIN task_evidence_snapshots t ON t.snapshot_id=b.snapshot_id
               WHERE t.task_id=%s AND b.finding_id=%s AND b.id=%s
               FOR KEY SHARE OF b, t""", (task_id, finding_id, binding_id),
        ).fetchone(), "evidence binding")

    def managed_document(self, conn, exp, ids):
        return conn.execute(
            """SELECT 1 FROM activity WHERE exploration_id=%s AND node_id=ANY(%s::bigint[])
               AND kind IN ('material_goal','material_published','material_result','document_published','document_result') LIMIT 1""", (exp, ids)
        ).fetchone() is not None

    def document_receipt(self, conn, exp, task_id, fact_id):
        return conn.execute(
            """SELECT a.metadata->'receipt' AS receipt, s.id AS asset, s.domain, s.type,
                      f.id AS candidate, f.trigger, f.status, f.verification_status, f.worker,
                      f.asset_ids, n.state AS finding_state
               FROM activity a
               JOIN exploration_anchors x ON x.node_id=a.node_id
               JOIN assets s ON s.id=x.asset_id
               JOIN task_asset_links l ON l.asset_id=s.id AND l.task_id=%s AND l.task_id=ANY(s.task_ids)
               LEFT JOIN findings f ON f.task_id=l.task_id AND f.id::text=a.metadata->'receipt'->>'candidate'
               LEFT JOIN exploration_nodes n ON n.id=f.node_id AND n.exploration_id=a.exploration_id
                    AND n.kind='finding' AND n.origin='mock'
               WHERE a.kind='document_result' AND a.exploration_id=%s AND a.node_id=%s LIMIT 2""",
            (task_id, exp, fact_id)).fetchall()

    def planning_rows(self, conn, exp):
        # 当前任务行已锁定。受控样本最多三个工作，超限交业务层拒绝。
        logs = conn.execute(
            """SELECT id,kind,node_id,metadata FROM activity WHERE exploration_id=%s
               AND kind IN ('document_plan','document_published','document_result','document_marker')
               ORDER BY id LIMIT 65""", (exp,)).fetchall()
        progress = conn.execute("SELECT * FROM planner_progress WHERE exploration_id=%s FOR UPDATE",
                                (exp,)).fetchone()
        nodes = conn.execute(
            """SELECT id,kind,state,origin,payload,content_version FROM exploration_nodes
               WHERE exploration_id=%s AND kind IN ('intent','fact') AND state!='origin'
               ORDER BY id LIMIT 7 FOR SHARE""", (exp,)).fetchall()
        ids = [n["id"] for n in nodes]
        edges = conn.execute(
            """SELECT src_id,rel,dst_id FROM exploration_edges WHERE exploration_id=%s
               AND (src_id=ANY(%s::bigint[]) OR dst_id=ANY(%s::bigint[])) LIMIT 16""",
            (exp, ids, ids)).fetchall()
        return logs, progress, nodes, {(e["src_id"], e["rel"], e["dst_id"]) for e in edges}

    def save_progress(self, conn, exp, meta):
        if meta["kind"] == "finish":
            conn.execute("DELETE FROM planner_progress WHERE exploration_id=%s", (exp,))
            return
        conn.execute(
            """INSERT INTO planner_progress(exploration_id,state,reason,fingerprint,failures,next_check_at)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT(exploration_id) DO UPDATE SET state=excluded.state, reason=excluded.reason,
               fingerprint=excluded.fingerprint, failures=excluded.failures,
               next_check_at=excluded.next_check_at, updated_at=now()""",
            (exp, meta["state"], meta["reason"], meta["fingerprint"], meta["failures"], meta["next"]))
