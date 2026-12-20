"""Task-scoped evidence import and review API."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from pentora.findings.models import EvidenceWrite, SnapshotID
from pentora.server.findings import Service
from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import Description, RequestBody
from pentora.tasks.access import require_task

router = APIRouter(prefix="/api", tags=["Evidence"])
JSON = [Depends(require_json)]


class EvidenceReview(RequestBody):
    decision: Literal["accepted", "needs_changes"]
    reason: Annotated[Description, Field(min_length=1)]


@router.post("/tasks/{task_id}/evidence", status_code=201, dependencies=JSON)
def import_evidence(task_id: ResourceID, body: EvidenceWrite, service: Service):
    return service.import_evidence(task_id, body)


@router.get("/tasks/{task_id}/evidence")
def list_evidence(task_id: ResourceID, db: DB, after_id: SnapshotID | None = None, limit: PageSize = 50):
    with db.connect() as conn:
        require_task(conn, task_id)
        return conn.execute(
            """
            SELECT s.id, s.source_traffic_id, s.captured_at, s.url, s.method, s.status, s.content_type,
                s.req_hash, s.resp_hash, s.req_len, s.resp_len, s.created_at
            FROM task_evidence_snapshots e JOIN traffic_evidence_snapshots s ON s.id = e.snapshot_id
            WHERE e.task_id = %s AND s.id > %s ORDER BY s.id LIMIT %s
            """, (task_id, after_id or "", limit),
        ).fetchall()


@router.get("/tasks/{task_id}/evidence/{snapshot_id}")
def get_evidence(task_id: ResourceID, snapshot_id: SnapshotID, db: DB):
    with db.connect() as conn:
        require_task(conn, task_id)
        row = conn.execute(
            """
            SELECT s.* FROM task_evidence_snapshots e JOIN traffic_evidence_snapshots s ON s.id = e.snapshot_id
            WHERE e.task_id = %s AND s.id = %s
            """, (task_id, snapshot_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "evidence not found for this task")
        return row


@router.post("/tasks/{task_id}/evidence/{snapshot_id}/reviews", status_code=201, dependencies=JSON)
def add_review(task_id: ResourceID, snapshot_id: SnapshotID, body: EvidenceReview, db: DB):
    with db.connect() as conn:
        require_task(conn, task_id)
        row = conn.execute(
            """
            INSERT INTO evidence_reviews (task_id, snapshot_id, decision, reason)
            SELECT task_id, snapshot_id, %s, %s FROM task_evidence_snapshots
            WHERE task_id = %s AND snapshot_id = %s FOR KEY SHARE
            RETURNING *
            """, (body.decision, body.reason, task_id, snapshot_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "evidence not found for this task")
        return row


@router.get("/tasks/{task_id}/evidence/{snapshot_id}/reviews")
def list_reviews(task_id: ResourceID, snapshot_id: SnapshotID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        require_task(conn, task_id)
        link = conn.execute(
            "SELECT 1 FROM task_evidence_snapshots WHERE task_id = %s AND snapshot_id = %s FOR KEY SHARE",
            (task_id, snapshot_id),
        ).fetchone()
        if link is None:
            raise HTTPException(404, "evidence not found for this task")
        return conn.execute(
            """
            SELECT * FROM evidence_reviews WHERE task_id = %s AND snapshot_id = %s AND id > %s
            ORDER BY id LIMIT %s
            """, (task_id, snapshot_id, after_id, limit),
        ).fetchall()
