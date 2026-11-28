"""Asset Graph HTTP API for manual inventory and authorization records."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg import errors, sql

from ...api import DB, MAX_ID, Cursor, PageSize, ResourceID, require_json
from .asset_alignment import IDENTITIES, fallback_key
from .models import AssetDelete, AssetLinkWrite, AssetType, AssetWrite, CompanyWrite, RelationWrite, ScopeWrite
from .scope import ScopeStore

router = APIRouter(prefix="/api", tags=["Asset Graph"])
JSON = [Depends(require_json)]


def require_row(row):
    if row is None:
        raise HTTPException(404, "resource not found")
    return row


@router.get("/assets")
def list_assets(
    db: DB, type: AssetType | None = None, company_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    after_id: Cursor = 0, limit: PageSize = 50,
):
    query = "SELECT * FROM asset_api_records WHERE id > %s"
    params = [after_id]
    if type is not None:
        query += " AND type = %s"
        params.append(type)
    if company_id is not None:
        query += " AND company_id = %s"
        params.append(company_id)
    with db.connect() as conn:
        return conn.execute(query + " ORDER BY id LIMIT %s", [*params, limit]).fetchall()


@router.post("/assets", dependencies=JSON)
def register_asset(body: AssetWrite, db: DB):
    try:
        with db.connect() as conn:
            columns = body.columns()
            row = conn.execute(
                sql.SQL("""
                    INSERT INTO assets ({}) VALUES ({})
                    RETURNING *
                """).format(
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
        with db.connect() as conn:
            if constraint == "asset_api_fallback_identity":
                return require_row(conn.execute(
                    """
                    SELECT a.* FROM asset_api_records a JOIN asset_api_fields f ON f.asset_id = a.id
                    WHERE f.type = %s AND f.identifier = %s AND f.fallback_key = ''
                    """, (body.type, body.identifier),
                ).fetchone())
            if constraint in IDENTITIES:
                predicate, fields = IDENTITIES[constraint]
                return require_row(conn.execute(
                    sql.SQL("SELECT * FROM asset_api_records WHERE ") + sql.SQL(predicate),
                    tuple(getattr(body, field) for field in fields),
                ).fetchone())
        raise
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "company not found") from exc


@router.get("/assets/counts")
def asset_counts(
    db: DB, task_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
):
    with db.connect() as conn:
        if task_id is None:
            rows = conn.execute("SELECT type, count(*) AS count FROM assets GROUP BY type")
        else:
            require_row(conn.execute("SELECT id FROM tasks WHERE id = %s", (task_id,)).fetchone())
            rows = conn.execute(
                """
                SELECT a.type, count(*) AS count FROM task_asset_links l
                JOIN assets a ON a.id = l.asset_id WHERE l.task_id = %s GROUP BY a.type
                """, (task_id,),
            )
        return {row["type"]: row["count"] for row in rows}


@router.delete("/assets", dependencies=JSON)
def delete_assets(body: AssetDelete, db: DB):
    with db.connect() as conn:
        deleted = conn.execute("DELETE FROM assets WHERE id = ANY(%s::bigint[])", (body.ids,)).rowcount
    return {"deleted": deleted}


@router.get("/assets/{asset_id}")
def get_asset(asset_id: ResourceID, db: DB):
    with db.connect() as conn:
        return require_row(conn.execute("SELECT * FROM asset_api_records WHERE id = %s", (asset_id,)).fetchone())


@router.put("/assets/{asset_id}", dependencies=JSON)
def update_asset(asset_id: ResourceID, body: AssetWrite, db: DB):
    try:
        with db.connect() as conn:
            current = require_row(conn.execute(
                "SELECT type FROM assets WHERE id = %s FOR UPDATE", (asset_id,),
            ).fetchone())
            columns = body.columns(reset_details=current["type"] != body.type)
            assignments = sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(column)) for column in columns
            )
            row = conn.execute(
                sql.SQL("UPDATE assets SET {}, updated_at = now() WHERE id = %s RETURNING *").format(assignments),
                [*columns.values(), asset_id],
            ).fetchone()
            conn.execute(
                """
                INSERT INTO asset_api_fields (asset_id, type, identifier, description, fallback_key)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (asset_id) DO UPDATE SET type = EXCLUDED.type,
                    identifier = EXCLUDED.identifier, description = EXCLUDED.description,
                    fallback_key = EXCLUDED.fallback_key
                """, (asset_id, body.type, body.identifier, body.description, fallback_key(row)),
            )
            return {**row, "identifier": body.identifier, "description": body.description}
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "asset identity already exists") from exc
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "company not found") from exc


@router.delete("/assets/{asset_id}", status_code=204)
def delete_asset(asset_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute("DELETE FROM assets WHERE id = %s RETURNING id", (asset_id,)).fetchone())
    return Response(status_code=204)


@router.get("/assets/{asset_id}/relations")
def list_relations(asset_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        require_row(conn.execute("SELECT id FROM assets WHERE id = %s", (asset_id,)).fetchone())
        return conn.execute(
            """
            SELECT * FROM asset_relations
            WHERE (source_asset_id = %s OR target_asset_id = %s) AND id > %s
            ORDER BY id LIMIT %s
            """, (asset_id, asset_id, after_id, limit),
        ).fetchall()


@router.post("/assets/{asset_id}/relations", dependencies=JSON)
def add_relation(asset_id: ResourceID, body: RelationWrite, db: DB):
    if asset_id == body.target_asset_id:
        raise HTTPException(422, "an asset cannot be related to itself")
    try:
        with db.connect() as conn:
            return conn.execute(
                """
                INSERT INTO asset_relations (source_asset_id, target_asset_id, relation)
                VALUES (%s, %s, %s)
                ON CONFLICT (source_asset_id, target_asset_id, relation)
                DO UPDATE SET relation = EXCLUDED.relation
                RETURNING *
                """, (asset_id, body.target_asset_id, body.relation.casefold()),
            ).fetchone()
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "source or target asset not found") from exc


@router.put("/assets/{asset_id}/relations/{relation_id}", dependencies=JSON)
def update_relation(asset_id: ResourceID, relation_id: ResourceID, body: RelationWrite, db: DB):
    if asset_id == body.target_asset_id:
        raise HTTPException(422, "an asset cannot be related to itself")
    try:
        with db.connect() as conn:
            return require_row(conn.execute(
                """
                UPDATE asset_relations SET target_asset_id = %s, relation = %s
                WHERE source_asset_id = %s AND id = %s RETURNING *
                """, (body.target_asset_id, body.relation.casefold(), asset_id, relation_id),
            ).fetchone())
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "target asset not found") from exc
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "asset relation already exists") from exc


@router.delete("/assets/{asset_id}/relations/{relation_id}", status_code=204)
def remove_relation(asset_id: ResourceID, relation_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "DELETE FROM asset_relations WHERE source_asset_id = %s AND id = %s RETURNING id",
            (asset_id, relation_id),
        ).fetchone())
    return Response(status_code=204)


@router.post("/companies", dependencies=JSON)
def register_company(body: CompanyWrite, db: DB):
    with db.connect() as conn:
        return conn.execute(
            """
            INSERT INTO companies (name, nkey, logo) VALUES (%s, %s, %s)
            ON CONFLICT (nkey) DO UPDATE SET logo = COALESCE(EXCLUDED.logo, companies.logo)
            RETURNING id, name, logo, created_at, updated_at
            """, (body.name, " ".join(body.name.casefold().split()), body.logo),
        ).fetchone()


@router.get("/companies")
def list_companies(db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return conn.execute(
            "SELECT id, name, logo, created_at, updated_at FROM companies WHERE id > %s ORDER BY id LIMIT %s",
            (after_id, limit),
        ).fetchall()


@router.get("/companies/{company_id}")
def get_company(company_id: ResourceID, db: DB):
    with db.connect() as conn:
        return require_row(conn.execute(
            "SELECT id, name, logo, created_at, updated_at FROM companies WHERE id = %s", (company_id,),
        ).fetchone())


@router.put("/companies/{company_id}", dependencies=JSON)
def update_company(company_id: ResourceID, body: CompanyWrite, db: DB):
    try:
        with db.connect() as conn:
            return require_row(conn.execute(
                """
                UPDATE companies SET name = %s, nkey = %s, logo = %s
                WHERE id = %s RETURNING id, name, logo, created_at, updated_at
                """, (body.name, " ".join(body.name.casefold().split()), body.logo, company_id),
            ).fetchone())
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "company name already exists") from exc


@router.delete("/companies/{company_id}")
def delete_company(company_id: ResourceID, db: DB, delete_assets: bool = False):
    with db.connect() as conn:
        require_row(conn.execute(
            "SELECT id FROM companies WHERE id = %s FOR UPDATE", (company_id,),
        ).fetchone())
        assets_deleted = 0
        if delete_assets:
            assets_deleted = conn.execute(
                "DELETE FROM assets WHERE company_id = %s", (company_id,),
            ).rowcount
        conn.execute("DELETE FROM companies WHERE id = %s", (company_id,))
    return {"assets_deleted": assets_deleted}


@router.get("/tasks/{task_id}/assets")
def list_task_assets(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        require_row(conn.execute("SELECT id FROM tasks WHERE id = %s", (task_id,)).fetchone())
        return conn.execute(
            """
            SELECT a.*, l.source_summary, l.created_at AS linked_at
            FROM task_asset_links l JOIN asset_api_records a ON a.id = l.asset_id
            WHERE l.task_id = %s AND l.asset_id > %s ORDER BY l.asset_id LIMIT %s
            """, (task_id, after_id, limit),
        ).fetchall()


@router.put("/tasks/{task_id}/assets/{asset_id}", dependencies=JSON)
def link_asset(task_id: ResourceID, asset_id: ResourceID, body: AssetLinkWrite, db: DB):
    try:
        with db.connect() as conn:
            require_row(conn.execute("SELECT id FROM tasks WHERE id = %s", (task_id,)).fetchone())
            require_row(conn.execute(
                """
                UPDATE assets SET task_ids = CASE WHEN %s = ANY(task_ids) THEN task_ids
                    ELSE array_append(task_ids, %s) END
                WHERE id = %s RETURNING id
                """, (task_id, task_id, asset_id),
            ).fetchone())
            return conn.execute(
                """
                INSERT INTO task_asset_links (task_id, asset_id, source_summary, source)
                VALUES (%s, %s, %s, 'manual')
                ON CONFLICT (task_id, asset_id) DO UPDATE SET source_summary = EXCLUDED.source_summary, source = EXCLUDED.source
                RETURNING *
                """, (task_id, asset_id, body.source_summary),
            ).fetchone()
    except errors.ForeignKeyViolation as exc:
        raise HTTPException(404, "task or asset not found") from exc


@router.delete("/tasks/{task_id}/assets/{asset_id}", status_code=204)
def unlink_asset(task_id: ResourceID, asset_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "UPDATE assets SET task_ids = array_remove(task_ids, %s) WHERE id = %s AND %s = ANY(task_ids) RETURNING id",
            (task_id, asset_id, task_id),
        ).fetchone())
    return Response(status_code=204)


@router.get("/companies/{company_id}/scope")
def company_scope(company_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return require_row(ScopeStore(db, company=True).list(company_id, after_id, limit))


@router.post("/companies/{company_id}/scope", dependencies=JSON)
def save_company_scope(company_id: ResourceID, body: ScopeWrite, db: DB):
    return require_row(ScopeStore(db, company=True).save(company_id, body))


@router.put("/companies/{company_id}/scope/{scope_id}", dependencies=JSON)
def update_company_scope(company_id: ResourceID, scope_id: ResourceID, body: ScopeWrite, db: DB):
    try:
        return require_row(ScopeStore(db, company=True).update(company_id, scope_id, body))
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "scope rule already exists") from exc


@router.delete("/companies/{company_id}/scope/{scope_id}", status_code=204)
def delete_company_scope(company_id: ResourceID, scope_id: ResourceID, db: DB):
    require_row(ScopeStore(db, company=True).delete(company_id, scope_id))
    return Response(status_code=204)


@router.get("/tasks/{task_id}/scope")
def task_scope(task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return require_row(ScopeStore(db, company=False).list(task_id, after_id, limit))


@router.post("/tasks/{task_id}/scope", dependencies=JSON)
def save_task_scope(task_id: ResourceID, body: ScopeWrite, db: DB):
    return require_row(ScopeStore(db, company=False).save(task_id, body))


@router.put("/tasks/{task_id}/scope/{scope_id}", dependencies=JSON)
def update_task_scope(task_id: ResourceID, scope_id: ResourceID, body: ScopeWrite, db: DB):
    try:
        return require_row(ScopeStore(db, company=False).update(task_id, scope_id, body))
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "scope rule already exists") from exc


@router.delete("/tasks/{task_id}/scope/{scope_id}", status_code=204)
def delete_task_scope(task_id: ResourceID, scope_id: ResourceID, db: DB):
    require_row(ScopeStore(db, company=False).delete(task_id, scope_id))
    return Response(status_code=204)
