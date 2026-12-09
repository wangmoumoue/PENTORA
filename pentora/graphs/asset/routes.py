"""Asset Graph HTTP API for manual inventory and authorization records."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import ValidationError
from psycopg import errors

from ...api import DB, MAX_ID, Cursor, PageSize, ResourceID, require_json
from .attribution import resolve_asset_company
from .dsl import compile_asset_dsl
from .models import (
    AssetAttach, AssetBatch, AssetDelete, AssetRecord, AssetType, AssetWrite, CompanyWrite, ScopeWrite,
)
from .scope import MANUAL_TASK_SCOPE_REASON, ScopeStore, add_manual_task_scope
from .store import AssetStore

router = APIRouter(prefix="/api", tags=["Asset Graph"])
JSON = [Depends(require_json)]


def require_row(row):
    if row is None:
        raise HTTPException(404, "resource not found")
    return row


@router.get("/assets")
def list_assets(
    db: DB, type: AssetType | None = None, company_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    task_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    offset: int = 0, limit: int = 50, dsl: str = "",
):
    limit = min(limit, 200) if limit > 0 else 50
    offset = max(offset, 0)
    conditions = []
    params = []
    if dsl:
        try:
            clause, params = compile_asset_dsl(dsl)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        conditions.append(clause)
    elif type is None and company_id is None and task_id is None:
        type = "root_domain"
    if type is not None:
        conditions.append("a.type = %s")
        params.append(type)
    if company_id is not None:
        conditions.append("a.company_id = %s")
        params.append(company_id)
    if task_id is not None and (dsl or company_id is None):
        conditions.append("%s = ANY(a.task_ids)")
        params.append(task_id)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with db.connect() as conn:
        total = conn.execute("SELECT count(*) AS total FROM assets a" + where, params).fetchone()["total"]
        if task_id is not None and (dsl or company_id is None):
            query = """
                SELECT a.*, l.source AS task_source, l.source_summary AS task_source_summary,
                       l.source_node_id AS task_source_node_id
                FROM assets a LEFT JOIN task_asset_links l ON l.asset_id = a.id AND l.task_id = %s
            """
            row_params = [task_id, *params]
        else:
            query = "SELECT a.* FROM assets a"
            row_params = params
        rows = conn.execute(
            query + where + " ORDER BY a.last_seen DESC, a.id DESC LIMIT %s OFFSET %s",
            [*row_params, limit, offset],
        ).fetchall()
    return {"count": len(rows), "total": total, "assets": [AssetRecord.from_row(row) for row in rows]}


@router.post("/assets", dependencies=JSON)
def register_asset(body: AssetBatch, db: DB):
    results, failures = [], []
    for index, item in enumerate(body.assets):
        try:
            asset = AssetWrite.model_validate(item)
            with db.connect() as conn:
                company_id, company_source = resolve_asset_company(conn, asset)
                if asset.company_id is not None:
                    company_id, company_source = asset.company_id, "explicit"
                row = AssetStore.register(
                    conn, asset, company_id=company_id, company_source=company_source, task_id=body.task_id,
                )
            results.append({"index": index, "id": row["id"], "type": row["type"]})
        except ValidationError as exc:
            failures.append({"index": index, "error": exc.errors()[0]["msg"]})
        except (errors.ForeignKeyViolation, errors.CheckViolation, errors.InvalidTextRepresentation) as exc:
            failures.append({"index": index, "error": exc.diag.message_primary})
    return {"results": results or None, "errors": failures or None}


@router.get("/assets/counts")
def asset_counts(
    db: DB, task_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
):
    with db.connect() as conn:
        if task_id is None:
            rows = conn.execute("SELECT type, count(*) AS count FROM assets GROUP BY type")
        else:
            rows = conn.execute(
                "SELECT type, count(*) AS count FROM assets WHERE %s = ANY(task_ids) GROUP BY type",
                (task_id,),
            )
        return {row["type"]: row["count"] for row in rows}


@router.delete("/assets", dependencies=JSON)
def delete_assets(body: AssetDelete, db: DB):
    with db.connect() as conn:
        deleted = conn.execute("DELETE FROM assets WHERE id = ANY(%s::bigint[])", (body.ids,)).rowcount
    return {"deleted": deleted}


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


@router.post("/tasks/{task_id}/assets", dependencies=JSON)
def attach_assets(task_id: ResourceID, body: AssetAttach, db: DB):
    entries = None
    if body.scope is not None:
        try:
            entries = body.scope_entries()
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    with db.connect() as conn:
        require_row(conn.execute(
            "SELECT id FROM tasks WHERE id = %s AND deleted_at IS NULL FOR SHARE", (task_id,),
        ).fetchone())
        if entries is not None:
            linked = existing = added = reused = 0
            for asset, rule in entries:
                if asset is not None:
                    company_id, company_source = resolve_asset_company(conn, asset)
                    row = AssetStore.upsert(conn, asset, company_id=company_id, company_source=company_source)
                    if task_id in row["task_ids"]:
                        existing += 1
                    else:
                        linked += 1
                    AssetStore.link_task(
                        conn, task_id, row["id"], source="manual",
                        summary=MANUAL_TASK_SCOPE_REASON,
                    )
                if add_manual_task_scope(conn, task_id, **rule):
                    added += 1
                else:
                    reused += 1
            return {
                "requested": len(body.scope), "assets_linked": linked, "assets_existing": existing,
                "scopes_added": added, "scopes_existing": reused,
            }
        ids = sorted(set(body.asset_ids))
        assets = conn.execute(
            "SELECT %s = ANY(task_ids) AS attached FROM assets WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
            (task_id, ids),
        ).fetchall()
        if len(assets) != len(ids):
            raise HTTPException(404, "asset not found")
        existing = sum(asset["attached"] for asset in assets)
        for asset_id in ids:
            AssetStore.link_task(conn, task_id, asset_id, source="manual", summary=body.source_summary)
    return {"requested": len(ids), "existing": existing, "attached": len(ids) - existing}


@router.delete("/tasks/{task_id}/assets/{asset_id}")
def unlink_asset(task_id: ResourceID, asset_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "UPDATE assets SET task_ids = array_remove(task_ids, %s) WHERE id = %s AND %s = ANY(task_ids) RETURNING id",
            (task_id, asset_id, task_id),
        ).fetchone())
    return {"detached": asset_id}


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
