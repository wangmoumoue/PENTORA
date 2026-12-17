"""Manual approval history for assets registered to a task."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from pentora.tasks.access import require_task
from pentora.graphs.asset.models import public_label
from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import Description, RequestBody
from pentora.governance.access import load_scope_rules
from pentora.governance.scope import review_asset_scope

router = APIRouter(prefix="/api/tasks/{task_id}/assets/{asset_id}", tags=["Target Approvals"])


class TargetApproval(RequestBody):
    decision: Literal["approved", "rejected"]
    reason: Annotated[Description, Field(min_length=1)]


@router.post("/approvals", status_code=201, dependencies=[Depends(require_json)])
def add_approval(task_id: ResourceID, asset_id: ResourceID, body: TargetApproval, db: DB):
    with db.connect() as conn:
        require_task(conn, task_id, writable=True)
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
        # 与授权检查共用已批准的任务及公司规则，排除待审批的资产导入范围。
        rules = load_scope_rules(conn, task_id)
    try:
        result = review_asset_scope(asset, rules)
        for item in result["identifiers"]:
            item["value"] = public_label(item["value"])
        return result
    except ValueError as exc:
        raise HTTPException(422, "asset has an invalid stored domain or IP") from exc
