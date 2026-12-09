"""ARTEX-compatible task asset coverage summary and coverage graph."""

from urllib.parse import urlsplit

from ...tasks.models import rfc3339

CONTEXT_TASKS = """
context_tasks AS (
    SELECT t.id AS task_id, t.exploration_id
    FROM tasks t
    WHERE t.id = %s AND t.deleted_at IS NULL
    UNION ALL
    SELECT source.id, source.exploration_id
    FROM task_relations relation
    JOIN tasks source ON source.id = relation.source_task_id AND source.deleted_at IS NULL
    WHERE relation.task_id = %s
)
"""

DECLARED_SCOPE_FILTER = """(ts.source <> 'auto' OR EXISTS (
    SELECT 1 FROM task_scope d
    WHERE d.task_id = ts.task_id AND d.source <> 'auto' AND (
        (d.kind IN ('root_domain', 'subdomain') AND ts.domain IS NOT NULL
         AND (ts.domain = d.domain OR right(ts.domain, length(d.domain) + 1) = '.' || d.domain))
        OR (d.kind IN ('ip', 'cidr') AND ts.net IS NOT NULL AND ts.net <<= d.net)
    )
))"""

COVERAGE_CTE = """
WITH
""" + CONTEXT_TASKS + """,
target AS (
    SELECT DISTINCT a.id, a.type,
           COALESCE(a.url, a.domain, a.ip, a.app_name, a.root_domain, '') AS label
    FROM assets a
    JOIN task_scope ts ON (
         (ts.kind = 'company' AND a.company_id = ts.company_id)
      OR (ts.kind = 'root_domain' AND a.root_domain = ts.domain)
      OR (ts.kind = 'subdomain' AND a.domain = ts.domain)
      OR (ts.kind IN ('ip', 'cidr') AND ts.net >>= try_inet(a.ip))
      OR (ts.kind = 'icp' AND (
           lower(regexp_replace(COALESCE(a.icp, ''), '[[:space:]]+', '', 'g')) = ts.value
        OR lower(regexp_replace(COALESCE(a.app_icp, ''), '[[:space:]]+', '', 'g')) = ts.value
      ))
    )
    JOIN context_tasks ctx ON ctx.task_id = ts.task_id
    WHERE """ + DECLARED_SCOPE_FILTER + """
    UNION
    SELECT a.id, a.type,
           COALESCE(a.url, a.domain, a.ip, a.app_name, a.root_domain, '') AS label
    FROM assets a
    JOIN exploration_anchors ea ON ea.asset_id = a.id
    JOIN exploration_nodes en ON en.id = ea.node_id AND en.kind = 'fact'
    JOIN context_tasks ctx ON ctx.exploration_id = en.exploration_id
),
tested AS (
    SELECT DISTINCT ea.asset_id
    FROM exploration_anchors ea
    JOIN exploration_nodes en ON en.id = ea.node_id AND en.kind = 'fact'
    JOIN context_tasks ctx ON ctx.exploration_id = en.exploration_id
)
"""


def task_coverage(conn, task_id):
    """Return the ARTEX coverage summary for one live task."""
    scope_rows = conn.execute(
        "WITH " + CONTEXT_TASKS + """
        SELECT count(*) AS total FROM task_scope ts
        JOIN context_tasks ctx ON ctx.task_id = ts.task_id
        """, (task_id, task_id),
    ).fetchone()["total"]
    rows = conn.execute(
        COVERAGE_CTE + """
        SELECT t.type, count(*) AS total,
               count(*) FILTER (WHERE t.id IN (SELECT asset_id FROM tested)) AS tested
        FROM target t GROUP BY t.type ORDER BY t.type
        """, (task_id, task_id),
    ).fetchall()
    denominator = sum(row["total"] for row in rows)
    tested = sum(row["tested"] for row in rows)
    return {
        "enabled": True,
        "scope_rows": scope_rows,
        "denominator": denominator,
        "tested": tested,
        "pct": tested / denominator if denominator else None,
        "by_type": [
            {"type": row["type"], "total": row["total"], "tested": row["tested"]}
            for row in rows
        ],
    }


def coverage_ledger(conn, task):
    task_id = task["id"]
    entries = conn.execute(
        """
        SELECT surface, risk_area, outcome, evidence, reason, worker, intent_id, updated_at
        FROM coverage_ledger WHERE task_id = %s ORDER BY risk_area, surface
        """, (task_id,),
    ).fetchall()
    classes = conn.execute(
        """
        SELECT DISTINCT lower(btrim(payload->>'vulnclass')) AS risk_area
        FROM exploration_nodes WHERE exploration_id = %s AND kind = 'goal'
          AND COALESCE(btrim(payload->>'vulnclass'), '') <> ''
        """, (task["exploration_id"],),
    )
    seen = {normalize_risk_area(entry["risk_area"]) for entry in entries}
    unexamined = sorted({normalize_risk_area(row["risk_area"]) for row in classes} - seen - {""})
    gaps = [{"kind": "unrecorded_risk_class", "risk_area": area} for area in unexamined]
    for entry in entries:
        outcome = entry["outcome"]
        gap = None
        if outcome == "needs_follow_up":
            gap = "needs_follow_up"
        elif outcome == "no_issue_found" and not entry["evidence"].strip():
            gap = "missing_evidence"
        elif outcome in ("ruled_out", "not_applicable") and not entry["reason"].strip():
            gap = "missing_reason"
        if gap:
            item = {"kind": gap, "risk_area": entry["risk_area"]}
            if entry["surface"]:
                item["surface"] = entry["surface"]
            gaps.append(item)
        for field in ("worker", "intent_id"):
            if not entry[field]:
                del entry[field]
        entry["updated_at"] = rfc3339(entry["updated_at"], fractional=True)

    findings = conn.execute(
        """
        SELECT lower(btrim(vulnclass)) AS risk_area, count(*) AS total
        FROM findings WHERE task_id = %s AND btrim(vulnclass) <> '' GROUP BY 1
        """, (task_id,),
    )
    return {
        "entries": entries, "gaps": gaps, "unexamined": unexamined,
        "findings_by_class": {row["risk_area"]: row["total"] for row in findings},
        "completeness": coverage_completeness(task),
    }


def normalize_risk_area(value):
    cleaned = "".join(
        " " if ord(char) < 32 or 127 <= ord(char) <= 159 or char in "\u2028\u2029" else char
        for char in value
    )
    return " ".join(cleaned.split()).lower()


def coverage_completeness(task):
    status = task["status"]
    if task["end_reason"] == "budget":
        state = "budget"
    elif status == "timeout" or (status == "done" and task["past_deadline"]):
        state = "timeout"
    elif status == "failed":
        state = "aborted"
    elif task["paused"] or status == "paused":
        state = "paused"
    elif status == "done":
        state = "complete"
    else:
        state = "in_progress"
    caveat = (
        "Run ended normally. Classes listed as unexamined were not tested and are not clean."
        if state == "complete"
        else f"Incomplete scan ({state}): the absence of a finding does not mean the target is clean; "
             "unexamined classes and open gaps were not covered."
    )
    return {"complete": state == "complete", "state": state, "caveat": caveat}


def _host_port(node):
    host = node.get("domain", "")
    port = node.get("port", 0)
    if not host and node.get("url"):
        parts = urlsplit(node["url"])
        host = parts.hostname or ""
        if not port:
            port = parts.port or (443 if parts.scheme == "https" else 80)
    if not host:
        host = node.get("ip", "")
    return host, port


def _asset_label(node):
    kind = node["kind"]
    if kind in ("endpoint", "service") and node.get("url"):
        return node["url"]
    if kind == "app" and node.get("app_name"):
        return node["app_name"]
    for key in ("url", "domain", "ip", "app_name", "root_domain"):
        if node.get(key):
            return node[key]
    return node["key"]


def coverage_graph(conn, task_id):
    """Return ARTEX's asset/company coverage graph for one live task."""
    rows = conn.execute(
        COVERAGE_CTE + """
        SELECT a.id, a.type, COALESCE(a.company_id, 0) AS company_id,
               COALESCE(a.domain, '') AS domain, COALESCE(a.root_domain, '') AS root_domain,
               COALESCE(a.ip, '') AS ip, COALESCE(a.url, '') AS url, COALESCE(a.port, 0) AS port,
               COALESCE(a.service_type, '') AS service_type, COALESCE(a.app_name, '') AS app_name,
               COALESCE(a.page_title, '') AS page_title, COALESCE(a.status_code, 0) AS status_code,
               (a.id IN (SELECT asset_id FROM tested)) AS tested
        FROM assets a JOIN target t ON t.id = a.id
        ORDER BY a.id
        """, (task_id, task_id),
    ).fetchall()

    nodes, edges = [], []
    by_key = {}
    root_by_domain, sub_by_domain, ip_by_addr = {}, {}, {}
    svc_by_host, svc_by_host_port = {}, {}
    company_ids = set()

    def add(node):
        key = node["key"]
        if key in by_key:
            return by_key[key]
        nodes.append(node)
        by_key[key] = node
        return node

    for row in rows:
        node = {
            "key": f"a:{row['id']}", "kind": row["type"], "asset_id": row["id"],
            "tested": bool(row["tested"]), "in_scope": True,
        }
        for key, value in (
            ("company_id", row["company_id"]), ("domain", row["domain"]),
            ("root_domain", row["root_domain"]), ("ip", row["ip"]), ("url", row["url"]),
            ("port", row["port"]), ("service_type", row["service_type"]),
            ("app_name", row["app_name"]), ("page_title", row["page_title"]),
            ("status_code", row["status_code"]),
        ):
            if value:
                node[key] = value
        node["label"] = _asset_label(node)
        add(node)
        kind = node["kind"]
        if kind == "root_domain" and node.get("domain"):
            root_by_domain[node["domain"]] = node["key"]
        elif kind == "subdomain" and node.get("domain"):
            sub_by_domain[node["domain"]] = node["key"]
        elif kind == "ip" and node.get("ip"):
            ip_by_addr[node["ip"]] = node["key"]
        elif kind == "service":
            host, port = _host_port(node)
            if host:
                svc_by_host[host] = node["key"]
                svc_by_host_port[f"{host}|{port}"] = node["key"]
        if node.get("company_id"):
            company_ids.add(node["company_id"])

    missing_roots = {
        node["root_domain"] for node in nodes
        if node["kind"] == "subdomain" and node.get("root_domain")
        and node["root_domain"] not in root_by_domain
    }
    roots = sorted(missing_roots)
    root_rows = {}
    if roots:
        for row in conn.execute(
            """
            SELECT domain, id, COALESCE(company_id, 0) AS company_id
            FROM assets WHERE type = 'root_domain' AND domain = ANY(%s) ORDER BY id
            """, (roots,),
        ):
            root_rows.setdefault(row["domain"], row)
    for root in roots:
        row = root_rows.get(root)
        if row is not None:
            node = {
                "key": f"a:{row['id']}", "kind": "root_domain", "label": root,
                "tested": False, "in_scope": False, "asset_id": row["id"], "domain": root,
            }
            if row["company_id"]:
                node["company_id"] = row["company_id"]
                company_ids.add(row["company_id"])
            add(node)
        else:
            node = {
                "key": f"r:{root}", "kind": "root_domain", "label": root,
                "tested": False, "in_scope": False, "domain": root,
            }
            add(node)
        root_by_domain[root] = node["key"]

    ids = [value for value in company_ids if f"c:{value}" not in by_key]
    if ids:
        for row in conn.execute(
            "SELECT id, name FROM companies WHERE id = ANY(%s) ORDER BY id", (sorted(ids),),
        ):
            add({
                "key": f"c:{row['id']}", "kind": "company", "label": row["name"],
                "tested": False, "in_scope": False, "company_id": row["id"],
            })

    def first_of(*keys):
        for key in keys:
            if key and key in by_key:
                return key
        return ""

    def link(child, parent):
        if parent and parent != child and parent in by_key:
            edges.append({"src": child, "dst": parent})

    for node in nodes:
        kind = node["kind"]
        if kind == "subdomain":
            link(node["key"], root_by_domain.get(node.get("root_domain", ""), ""))
        elif kind in ("root_domain", "app", "ip"):
            if node.get("company_id"):
                link(node["key"], f"c:{node['company_id']}")
        elif kind == "service":
            host, port = _host_port(node)
            link(node["key"], first_of(
                sub_by_domain.get(node.get("domain", "")),
                ip_by_addr.get(node.get("ip", "")),
                root_by_domain.get(node.get("root_domain", "")),
            ))
        elif kind == "endpoint":
            host, port = _host_port(node)
            link(node["key"], first_of(
                svc_by_host_port.get(f"{host}|{port}"), svc_by_host.get(host),
                sub_by_domain.get(host), sub_by_domain.get(node.get("domain", "")),
                ip_by_addr.get(host), ip_by_addr.get(node.get("ip", "")),
                root_by_domain.get(node.get("root_domain", "")),
            ))

    return {"nodes": nodes, "edges": edges}
