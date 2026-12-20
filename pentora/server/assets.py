"""Asset Graph HTTP API for manual inventory and authorization records."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from psycopg import Error, OperationalError, errors

from pentora.server.api import DB, MAX_ID, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.asset.coverage import coverage_graph, coverage_ledger, task_coverage
from pentora.graphs.asset.models import (
    AssetAttach, AssetBatch, AssetDelete, AssetType, CompanyScopeWrite,
    CompanyWrite, IntentAssetsResponse, TaskScopeWrite,
)
from pentora.graphs.asset.scope import (
    CompanyScopeValidationError, ScopeStore, add_company_scope,
    add_operator_task_scope, recompute_company_attribution,
    task_scope_record,
)
from pentora.graphs.asset.service import AssetInUse, AssetService, InvalidAssetRequest
from pentora.graphs.asset.store import AssetNotFound
from pentora.tasks.access import require_task
from pentora.tasks.repository import SELECT_TASK

router = APIRouter(prefix="/api", tags=["Asset Graph"])
JSON = [Depends(require_json)]


def asset_service(request: Request):
    try:
        yield request.app.state.assets
    except AssetNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except AssetInUse as exc:
        raise HTTPException(409, str(exc)) from exc
    except InvalidAssetRequest as exc:
        raise HTTPException(400, str(exc)) from exc
    except OperationalError:
        raise
    except Error:
        # 未知数据库异常已由服务回滚，禁止把 SQL 和参数写入异常响应。
        raise HTTPException(500, "asset database error") from None


Service = Annotated[AssetService, Depends(asset_service)]


def require_row(row):
    if row is None:
        raise HTTPException(404, "resource not found")
    return row


@router.get("/assets")
def list_assets(
    service: Service, type: AssetType | None = None,
    company_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    task_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None,
    offset: int = 0, limit: int = 50, dsl: str = "",
):
    return service.list(asset_type=type, company_id=company_id, task_id=task_id,
                        offset=offset, limit=limit, dsl=dsl)


@router.post("/assets", dependencies=JSON)
def register_asset(body: AssetBatch, service: Service):
    return service.register(body)


@router.get("/assets/counts")
def asset_counts(service: Service, task_id: Annotated[int, Query(ge=1, le=MAX_ID)] | None = None):
    return service.counts(task_id)


@router.delete("/assets", dependencies=JSON)
def delete_assets(body: AssetDelete, service: Service):
    try:
        return service.delete(body)
    except InvalidAssetRequest as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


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


@router.post("/companies/reattribute")
def reattribute_companies(db: DB):
    with db.connect() as conn:
        recompute_company_attribution(conn)
    return {"ok": True}


@router.delete("/companies/{company_id}")
def delete_company(company_id: ResourceID, service: Service, delete_assets: bool = False):
    return service.delete_company(company_id, delete_assets=delete_assets)


@router.post("/tasks/{task_id}/assets", dependencies=JSON)
def attach_assets(task_id: ResourceID, body: AssetAttach, service: Service):
    return service.attach(task_id, body)


@router.delete("/tasks/{task_id}/assets/{asset_id}")
def unlink_asset(task_id: ResourceID, asset_id: ResourceID, service: Service):
    return service.detach(task_id, asset_id)


@router.get("/tasks/{task_id}/intent-assets", response_model=IntentAssetsResponse, response_model_exclude_none=True)
def list_intent_assets(task_id: ResourceID, service: Service):
    return service.intent_assets(task_id)


@router.get("/companies/{company_id}/scope")
def company_scope(company_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return require_row(ScopeStore(db, company=True).list(company_id, after_id, limit))


@router.post("/companies/{company_id}/scope", dependencies=JSON)
def save_company_scope(company_id: ResourceID, body: CompanyScopeWrite, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "SELECT id FROM companies WHERE id = %s", (company_id,),
        ).fetchone())
        try:
            return add_company_scope(
                conn, company_id, list(body.scope_inputs()), body.reason, body.reset,
            )
        except CompanyScopeValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.delete("/companies/{company_id}/scope/{scope_id}", status_code=204)
def delete_company_scope(company_id: ResourceID, scope_id: ResourceID, db: DB):
    require_row(ScopeStore(db, company=True).delete(company_id, scope_id))
    return Response(status_code=204)


@router.get("/tasks/{task_id}/coverage")
def task_coverage_summary(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        task = conn.execute(
            SELECT_TASK + " AND t.id = %s", (task_id,),
        ).fetchone()
        if task is None:
            return JSONResponse({"error": "task not found"}, status_code=404)
        if not task["coverage_enabled"]:
            return {
                "enabled": False, "scope_rows": 0, "denominator": 0, "tested": 0,
                "pct": None, "by_type": [],
            }
        return {**task_coverage(conn, task_id), **coverage_ledger(conn, task)}


@router.get("/tasks/{task_id}/coverage-graph")
def task_coverage_graph(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "SELECT id FROM tasks WHERE id = %s AND deleted_at IS NULL", (task_id,),
        ).fetchone())
        return coverage_graph(conn, task_id)


@router.get("/tasks/{task_id}/scope")
def task_scope(task_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_row(conn.execute(
            "SELECT id FROM tasks WHERE id = %s AND deleted_at IS NULL", (task_id,),
        ).fetchone())
        rows = conn.execute(
            """
            WITH context_tasks AS (
                SELECT id AS task_id FROM tasks
                WHERE id = %s AND deleted_at IS NULL
                UNION ALL
                SELECT source.id
                FROM task_relations relation
                JOIN tasks source ON source.id = relation.source_task_id AND source.deleted_at IS NULL
                WHERE relation.task_id = %s
            )
            SELECT ts.*, COALESCE(c.name, '') AS company_name
            FROM task_scope ts
            JOIN context_tasks ctx ON ctx.task_id = ts.task_id
            LEFT JOIN companies c ON c.id = ts.company_id
            ORDER BY CASE WHEN ts.task_id = %s THEN 0 ELSE 1 END, ts.id
            """, (task_id, task_id, task_id),
        ).fetchall()
    return {"scope": [task_scope_record(row) for row in rows]}


@router.post("/tasks/{task_id}/scope", dependencies=JSON)
def save_task_scope(task_id: ResourceID, body: TaskScopeWrite, db: DB):
    with db.connect() as conn:
        row = add_operator_task_scope(conn, task_id, body.kind, body.value, body.reason)
    return task_scope_record(row)


@router.delete("/tasks/{task_id}/scope/{scope_id}", status_code=204)
def delete_task_scope(task_id: ResourceID, scope_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_task(conn, task_id, writable=True)
        require_row(conn.execute(
            "DELETE FROM task_scope WHERE task_id=%s AND id=%s RETURNING id", (task_id, scope_id),
        ).fetchone())
    return Response(status_code=204)
