"""Task-scoped evidence import and review API."""

from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from pentora.server.api import DB, MAX_ID, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import Description, Label, RequestBody
from pentora.tasks.repository import require_task

router = APIRouter(prefix="/api", tags=["Evidence"])
JSON = [Depends(require_json)]

Nonnegative = Annotated[int, Field(strict=True, ge=0, le=MAX_ID)]
Digest = Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")]
SnapshotID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
EvidenceURL = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"^https?://[^\s\x00]+$")]


class EvidenceWrite(RequestBody):
    source_traffic_id: Label
    captured_at: Nonnegative
    url: EvidenceURL
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"]
    status: Annotated[int, Field(strict=True, ge=100, le=599)]
    content_type: Description = ""
    req_head: Description = ""
    resp_head: Description = ""
    req_hash: Digest
    resp_hash: Digest
    req_len: Nonnegative
    resp_len: Nonnegative


class EvidenceReview(RequestBody):
    decision: Literal["accepted", "needs_changes"]
    reason: Annotated[Description, Field(min_length=1)]


@router.post("/tasks/{task_id}/evidence", status_code=201, dependencies=JSON)
def import_evidence(task_id: ResourceID, body: EvidenceWrite, db: DB):
    snapshot_id = uuid4().hex
    with db.connect() as conn:
        require_task(conn, task_id)
        row = conn.execute(
            """
            INSERT INTO traffic_evidence_snapshots (
                id, source_traffic_id, captured_at, url, method, status, content_type,
                req_head, resp_head, req_hash, resp_hash, req_len, resp_len
            ) VALUES (
                %(id)s, %(source_traffic_id)s, %(captured_at)s, %(url)s, %(method)s, %(status)s,
                %(content_type)s, %(req_head)s, %(resp_head)s, %(req_hash)s, %(resp_hash)s, %(req_len)s, %(resp_len)s
            ) RETURNING *
            """, {**body.model_dump(), "id": snapshot_id},
        ).fetchone()
        conn.execute(
            "INSERT INTO task_evidence_snapshots (task_id, snapshot_id) VALUES (%s, %s)",
            (task_id, snapshot_id),
        )
    return row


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
