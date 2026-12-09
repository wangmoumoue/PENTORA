"""Reusable asset upsert and task-link operations."""

from ipaddress import ip_address

from psycopg import sql

from .attribution import resolve_asset_company
from .models import AssetWrite


# The conflict targets match the partial unique indexes in the ARTEX schema.
UPSERT_RULES = {
    ("root_domain", None): ("(domain) WHERE type = 'root_domain'", ("icp",), ()),
    ("subdomain", None): (
        "(domain, COALESCE(record_type,'')) WHERE type = 'subdomain'",
        ("ip", "c_segment", "icp"), ("record_value",),
    ),
    ("ip", None): ("(ip) WHERE type = 'ip'", (), ("bound_domains",)),
    ("app", "bundle"): (
        "(bundle_id) WHERE type = 'app' AND bundle_id IS NOT NULL",
        ("app_name", "category", "app_description", "app_icp"), (),
    ),
    ("app", None): (
        "(app_name) WHERE type = 'app' AND bundle_id IS NULL",
        ("category", "app_description", "app_icp"), (),
    ),
    ("service", "http"): (
        "(url) WHERE type = 'service' AND service_type = 'http'",
        ("ip", "c_segment", "status_code", "content_length", "page_title", "favicon_mmh3"),
        ("technologies",),
    ),
    ("service", "other"): (
        "(COALESCE(domain,''), COALESCE(ip,''), port, service_name) "
        "WHERE type = 'service' AND service_type = 'other'",
        ("domain", "ip", "c_segment"), (),
    ),
    ("endpoint", None): (
        "(url, method) WHERE type = 'endpoint'", ("ip", "c_segment"), (),
    ),
}

MERGE_FIELDS = {
    "root_domain": ("extra = assets.extra || EXCLUDED.extra",),
    "service": (
        """auth = ARRAY(
            SELECT DISTINCT ON (item::text) item
            FROM unnest(assets.auth || EXCLUDED.auth) AS item
            ORDER BY item::text
        )""",
    ),
    "subdomain": ("extra = assets.extra || EXCLUDED.extra",),
    "ip": (
        "c_segment = COALESCE(assets.c_segment, EXCLUDED.c_segment)",
        """open_ports = ARRAY(
            SELECT DISTINCT ON (port) jsonb_set(item, '{port}', to_jsonb(port))
            FROM (
                SELECT item, ordinal, CASE WHEN item->>'port' ~ '^[0-9]{1,5}$'
                    THEN (item->>'port')::int END AS port
                FROM unnest(assets.open_ports || EXCLUDED.open_ports)
                    WITH ORDINALITY AS entry(item, ordinal)
            ) AS ports
            WHERE port BETWEEN 1 AND 65535
            ORDER BY port, COALESCE(item->>'service', '') = '', ordinal
        )""",
    ),
    "endpoint": (
        """params = ARRAY(
            SELECT DISTINCT ON (item->>'location', item->>'name') item
            FROM unnest(assets.params || EXCLUDED.params) AS item
            ORDER BY item->>'location', item->>'name', item::text DESC
        )""",
    ),
}


def is_ip_literal(value):
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


class AssetStore:
    """Asset writes shared by the HTTP API and collection pipelines."""

    @staticmethod
    def upsert(conn, body, *, company_id, company_source=None):
        columns = body.columns(company_id=company_id, company_source=company_source or "scope")
        identity = (body.type, body.service_type) if body.type == "service" else (body.type, None)
        if body.type == "app" and body.bundle_id:
            identity = ("app", "bundle")
        if identity not in UPSERT_RULES:
            raise ValueError(f"unsupported asset type: {body.type}")
        conflict, scalar_fields, array_fields = UPSERT_RULES[identity]
        assignments = [
            f"{field} = COALESCE(EXCLUDED.{field}, assets.{field})" for field in scalar_fields
        ]
        assignments.extend(
            f"{field} = ARRAY(SELECT DISTINCT unnest(assets.{field} || EXCLUDED.{field}))"
            for field in array_fields
        )
        assignments.extend(MERGE_FIELDS.get(body.type, ()))
        assignments.extend((
            """company_id = CASE WHEN assets.company_source = 'explicit' AND assets.company_id IS NOT NULL
                   THEN assets.company_id ELSE COALESCE(EXCLUDED.company_id, assets.company_id) END""",
            """company_source = CASE WHEN assets.company_source = 'explicit' AND assets.company_id IS NOT NULL
                   THEN 'explicit' WHEN EXCLUDED.company_id IS NOT NULL THEN EXCLUDED.company_source
                   ELSE assets.company_source END""",
            "last_seen = now()",
        ))
        return conn.execute(
            sql.SQL("INSERT INTO assets ({}) VALUES ({}) ON CONFLICT {} DO UPDATE SET {} RETURNING *").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                sql.SQL(conflict),
                sql.SQL(", ").join(map(sql.SQL, assignments)),
            ),
            list(columns.values()),
        ).fetchone()

    @staticmethod
    def ensure_root(conn, body, task_id=None):
        if body.type not in ("subdomain", "service", "endpoint") or not body.root_domain:
            return None
        root = AssetWrite(type="root_domain", domain=body.root_domain)
        company_id, company_source = resolve_asset_company(conn, root)
        row = AssetStore.upsert(conn, root, company_id=company_id, company_source=company_source)
        if task_id is not None:
            AssetStore.link_task(
                conn, task_id, row["id"], source="system",
                summary="auto-associated during task execution",
            )
        return row

    @staticmethod
    def register(conn, body, *, company_id, company_source, task_id=None):
        if body.type == "subdomain" and body.record_type in ("A", "AAAA"):
            addresses = []
            for value in body.record_value or []:
                for part in value.split(","):
                    try:
                        address = str(ip_address(part.strip()))
                    except ValueError:
                        continue
                    addresses.append(address)
            for address in dict.fromkeys(addresses):
                ip_asset = AssetWrite(type="ip", ip=address, bound_domains=[body.domain])
                owner, source = resolve_asset_company(conn, ip_asset)
                ip_row = AssetStore.upsert(conn, ip_asset, company_id=owner, company_source=source)
                if task_id is not None:
                    AssetStore.link_task(conn, task_id, ip_row["id"], source="system")
            if addresses:
                body.ip = addresses[0]
                body.c_segment = AssetWrite(type="ip", ip=body.ip).c_segment
        row = AssetStore.upsert(conn, body, company_id=company_id, company_source=company_source)
        AssetStore.ensure_root(conn, body, task_id=task_id)
        if body.type in ("service", "endpoint") and body.domain and body.domain != body.root_domain:
            if not is_ip_literal(body.domain):
                host = AssetWrite(type="subdomain", domain=body.domain)
                owner, source = resolve_asset_company(conn, host)
                host_row = AssetStore.upsert(conn, host, company_id=owner, company_source=source)
                if task_id is not None:
                    AssetStore.link_task(conn, task_id, host_row["id"], source="system")
        if task_id is not None:
            AssetStore.link_task(
                conn, task_id, row["id"], source="api", summary="registered via the asset API",
            )
        return row

    @staticmethod
    def ingest(conn, body, *, task_company_id=None, task_id=None):
        if body.company_id is not None:
            company_id, source = body.company_id, "explicit"
        else:
            company_id, source = resolve_asset_company(conn, body, task_company_id=task_company_id)
        row = AssetStore.upsert(conn, body, company_id=company_id, company_source=source)
        AssetStore.ensure_root(conn, body, task_id=task_id)
        return row

    @staticmethod
    def intent_assets(conn, task_id):
        return conn.execute(
            """
            WITH context AS (
                SELECT id AS task_id, exploration_id, false AS inherited
                FROM tasks WHERE id = %(task_id)s AND deleted_at IS NULL
                UNION ALL
                SELECT source.id, source.exploration_id, true
                FROM task_relations relation
                JOIN tasks source ON source.id = relation.source_task_id AND source.deleted_at IS NULL
                WHERE relation.task_id = %(task_id)s
            )
            SELECT intent.id AS intent_id, asset.id AS asset_id, asset.type,
                   CASE asset.type
                     WHEN 'root_domain' THEN COALESCE(asset.domain, '')
                     WHEN 'subdomain' THEN COALESCE(asset.domain, '')
                     WHEN 'ip' THEN COALESCE(asset.ip, '')
                     WHEN 'app' THEN COALESCE(asset.app_name, '')
                     WHEN 'service' THEN COALESCE(
                         NULLIF(asset.url, ''),
                         NULLIF(concat_ws(':', COALESCE(NULLIF(asset.domain, ''), NULLIF(asset.ip, '')),
                                         asset.port::text), ''),
                         NULLIF(asset.service_name, ''), '#' || asset.id::text
                     )
                     WHEN 'endpoint' THEN COALESCE(NULLIF(asset.url, ''), '#' || asset.id::text)
                     ELSE '#' || asset.id::text
                   END AS label,
                   COALESCE(link.source, 'anchor') AS source,
                   COALESCE(NULLIF(link.source_summary, ''),
                            'intent anchored this asset on the blackboard') AS source_summary,
                   link.source_node_id, context.task_id AS source_task_id, context.inherited
            FROM context
            JOIN exploration_nodes intent ON intent.exploration_id = context.exploration_id
                                         AND intent.kind = 'intent'
            JOIN exploration_anchors anchor ON anchor.node_id = intent.id
            JOIN assets asset ON asset.id = anchor.asset_id
            LEFT JOIN task_asset_links link ON link.task_id = context.task_id AND link.asset_id = asset.id
            WHERE NOT context.inherited OR intent.state IN ('done', 'blocked', 'exhausted', 'stopped')
            ORDER BY context.inherited, intent.id DESC, asset.id
            """, {"task_id": task_id},
        ).fetchall()

    @staticmethod
    def link_task(conn, task_id, asset_id, *, source, summary="", source_node_id=None):
        conn.execute(
            """
            UPDATE assets SET task_ids = CASE WHEN %(task)s = ANY(task_ids) THEN task_ids
                ELSE array_append(task_ids, %(task)s) END
            WHERE id = %(asset)s AND EXISTS (
                SELECT 1 FROM tasks WHERE id = %(task)s AND deleted_at IS NULL
            )
            """, {"task": task_id, "asset": asset_id},
        )
        return conn.execute(
            """
            INSERT INTO task_asset_links (task_id, asset_id, source, source_summary, source_node_id)
            SELECT t.id, a.id, %(source)s, %(summary)s, %(node)s
            FROM tasks t JOIN assets a ON a.id = %(asset)s AND t.id = ANY(a.task_ids)
            WHERE t.id = %(task)s AND t.deleted_at IS NULL
            ON CONFLICT (task_id, asset_id) DO UPDATE SET
                source_summary = EXCLUDED.source_summary,
                source = EXCLUDED.source,
                source_node_id = CASE WHEN EXCLUDED.source = 'manual' THEN NULL
                    ELSE COALESCE(EXCLUDED.source_node_id, task_asset_links.source_node_id) END
            RETURNING *
            """, {"task": task_id, "asset": asset_id, "source": source, "summary": summary, "node": source_node_id},
        ).fetchone()
