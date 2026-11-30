"""Reusable asset upsert and task-link operations."""

from psycopg import errors, sql

from .asset_alignment import IDENTITIES, fallback_key
from .models import AssetWrite
from .attribution import resolve_asset_company


class AssetStore:
    """Asset writes shared by the HTTP API and collection pipelines."""

    @staticmethod
    def upsert(conn, body, *, company_id, company_source=None, enrich=False):
        columns = body.columns(company_id=company_id, company_source=company_source)
        try:
            with conn.transaction():
                row = conn.execute(
                    sql.SQL("INSERT INTO assets ({}) VALUES ({}) RETURNING *").format(
                        sql.SQL(", ").join(map(sql.Identifier, columns)),
                        sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                    ),
                    list(columns.values()),
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO asset_api_fields (asset_id, type, identifier, description, fallback_key)
                    VALUES (%s, %s, %s, %s, %s)
                    """, (row["id"], body.type, body.identifier, body.description, fallback_key(row)),
                )
                return {**row, "identifier": body.identifier, "description": body.description}
        except errors.UniqueViolation as exc:
            constraint = exc.diag.constraint_name
            if constraint == "asset_api_fallback_identity":
                row = conn.execute(
                    """
                    SELECT a.* FROM asset_api_records a JOIN asset_api_fields f ON f.asset_id = a.id
                    WHERE f.type = %s AND f.identifier = %s AND f.fallback_key = ''
                    """, (body.type, body.identifier),
                ).fetchone()
            elif constraint in IDENTITIES:
                predicate, fields = IDENTITIES[constraint]
                row = conn.execute(
                    sql.SQL("SELECT * FROM asset_api_records WHERE ") + sql.SQL(predicate),
                    tuple(getattr(body, field) for field in fields),
                ).fetchone()
            else:
                raise
            if row is None:
                raise
            if company_id is not None and row["company_id"] is None:
                conn.execute(
                    """
                    UPDATE assets SET company_id = %s, company_source = %s
                    WHERE id = %s
                    """, (company_id, company_source or "scope", row["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM asset_api_records WHERE id = %s", (row["id"],),
                ).fetchone()
            if enrich:
                details = {
                    key: value for key, value in columns.items()
                    if key not in ("type", "company_id", "company_source")
                    and value is not None and value != [] and value != {}
                }
                merge_arrays = {"bound_domains", "technologies", "record_value"}
                merge_json = {"extra"}
                plain = {
                    key: value for key, value in details.items()
                    if key not in merge_arrays and key not in merge_json
                }
                if plain:
                    assignments = sql.SQL(", ").join(
                        sql.SQL("{} = %s").format(sql.Identifier(column)) for column in plain
                    )
                    conn.execute(
                        sql.SQL("UPDATE assets SET {}, updated_at = now() WHERE id = %s").format(assignments),
                        [*plain.values(), row["id"]],
                    )
                for column in merge_arrays & details.keys():
                    conn.execute(
                        sql.SQL("""
                            UPDATE assets SET {} = (
                                SELECT ARRAY(SELECT DISTINCT unnest(COALESCE({}, '{{}}') || %s::text[]))
                            ), updated_at = now() WHERE id = %s
                        """).format(sql.Identifier(column), sql.Identifier(column)),
                        (details[column] or [], row["id"]),
                    )
                if "extra" in details:
                    conn.execute(
                        "UPDATE assets SET extra = COALESCE(extra, '{}'::jsonb) || %s, updated_at = now() WHERE id = %s",
                        (details["extra"], row["id"]),
                    )
                if body.description:
                    conn.execute(
                        "UPDATE asset_api_fields SET description = %s WHERE asset_id = %s",
                        (body.description, row["id"]),
                    )
                if details or body.description:
                    row = conn.execute(
                        "SELECT * FROM asset_api_records WHERE id = %s", (row["id"],),
                    ).fetchone()
            return row

    @staticmethod
    def ensure_root(conn, body, company_id, company_source, task_id=None):
        if body.type != "subdomain" or not body.root_domain or body.root_domain == body.identifier:
            return None
        root = AssetWrite(
            type="root_domain",
            identifier=body.root_domain,
            description=f"Root domain for {body.identifier}",
        )
        if company_id is None:
            company_id, company_source = resolve_asset_company(conn, root)
        row = AssetStore.upsert(conn, root, company_id=company_id, company_source=company_source)
        if task_id is not None:
            AssetStore.link_task(
                conn, task_id, row["id"], source="system",
                summary=f"Root domain for {body.identifier}",
            )
        return row

    @staticmethod
    def ingest(conn, body, *, task_company_id=None, task_id=None):
        if body.company_id is not None:
            company_id, source = body.company_id, "explicit"
        else:
            company_id, source = resolve_asset_company(conn, body, task_company_id=task_company_id)
        row = AssetStore.upsert(conn, body, company_id=company_id, company_source=source, enrich=True)
        AssetStore.ensure_root(conn, body, company_id, source, task_id=task_id)
        return row

    @staticmethod
    def link_task(conn, task_id, asset_id, *, source, summary="", source_node_id=None):
        link = conn.execute(
            """
            INSERT INTO task_asset_links (task_id, asset_id, source, source_summary, source_node_id)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (task_id, asset_id) DO UPDATE SET
                source_summary = CASE WHEN task_asset_links.source = 'manual'
                    THEN task_asset_links.source_summary ELSE EXCLUDED.source_summary END,
                source = CASE
                    WHEN task_asset_links.source = 'manual' THEN 'manual'
                    WHEN task_asset_links.source = 'discovery' AND EXCLUDED.source_node_id IS NULL
                        THEN 'discovery'
                    ELSE EXCLUDED.source END,
                source_node_id = COALESCE(EXCLUDED.source_node_id, task_asset_links.source_node_id)
            RETURNING *
            """, (task_id, asset_id, source, summary, source_node_id),
        ).fetchone()
        conn.execute(
            """
            UPDATE assets SET task_ids = CASE WHEN %s = ANY(task_ids) THEN task_ids
                ELSE array_append(task_ids, %s) END
            WHERE id = %s
            """, (task_id, task_id, asset_id),
        )
        return link

    @staticmethod
    def relate(conn, source_asset_id, target_asset_id, relation):
        if source_asset_id == target_asset_id:
            return None
        return conn.execute(
            """
            INSERT INTO asset_relations (source_asset_id, target_asset_id, relation)
            VALUES (%s, %s, %s)
            ON CONFLICT (source_asset_id, target_asset_id, relation) DO NOTHING
            RETURNING *
            """, (source_asset_id, target_asset_id, relation),
        ).fetchone()
