"""Manual approval history for assets registered to a task."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import Description, RequestBody
from pentora.tasks.repository import require_task
from pentora.governance.scope import review_asset_scope

router = APIRouter(prefix="/api/tasks/{task_id}/assets/{asset_id}", tags=["Target Approvals"])


class TargetApproval(RequestBody):
    decision: Literal["approved", "rejected"]
    reason: Annotated[Description, Field(min_length=1)]


@router.post("/approvals", status_code=201, dependencies=[Depends(require_json)])
def add_approval(task_id: ResourceID, asset_id: ResourceID, body: TargetApproval, db: DB):
    with db.connect() as conn:
        require_task(conn, task_id)
        row = conn.execute(
            """
            INSERT INTO task_target_approvals (task_id, asset_id, decision, reason)
            SELECT task_id, asset_id, %s, %s FROM task_asset_links
            WHERE task_id = %s AND asset_id = %s FOR KEY SHARE
            RETURNING *
            """, (body.decision, body.reason, task_id, asset_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "asset is not registered to this task")
        return row


@router.get("/approvals")
def list_approvals(task_id: ResourceID, asset_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        require_task(conn, task_id)
        if conn.execute("SELECT 1 FROM assets WHERE id = %s", (asset_id,)).fetchone() is None:
            raise HTTPException(404, "asset not found")
        return conn.execute(
            """
            SELECT * FROM task_target_approvals WHERE task_id = %s AND asset_id = %s AND id > %s
            ORDER BY id LIMIT %s
            """, (task_id, asset_id, after_id, limit),
        ).fetchall()


@router.get("/scope-review")
def review_scope(task_id: ResourceID, asset_id: ResourceID, db: DB):
    with db.connect() as conn:
        require_task(conn, task_id)
        asset = conn.execute(
            """
            SELECT a.id, a.type, a.domain, a.ip, a.c_segment, a.url FROM task_asset_links l
            JOIN assets a ON a.id = l.asset_id WHERE l.task_id = %s AND l.asset_id = %s
            """, (task_id, asset_id),
        ).fetchone()
        if asset is None:
            raise HTTPException(404, "asset is not registered to this task")
        rules = conn.execute(
            """
            SELECT id, kind, domain, net FROM task_scope
            WHERE task_id = %s
              AND kind IN ('root_domain', 'subdomain', 'ip', 'cidr')
            ORDER BY id
            """, (task_id,),
        ).fetchall()
    try:
        return review_asset_scope(asset, rules)
    except ValueError as exc:
        raise HTTPException(422, "asset has an invalid stored domain or IP") from exc
