"""Task category catalog."""

from fastapi import APIRouter, Depends, HTTPException, Response
from psycopg import errors

from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.graphs.common import Label, RequestBody

router = APIRouter(prefix="/api/task-categories", tags=["Task Categories"])


class CategoryWrite(RequestBody):
    name: Label


def category_key(name):
    return " ".join(name.casefold().split())


@router.get("")
def list_categories(db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM task_categories WHERE id > %s ORDER BY id LIMIT %s",
            (after_id, limit),
        ).fetchall()


@router.post("", status_code=201, dependencies=[Depends(require_json)])
def create_category(body: CategoryWrite, db: DB):
    try:
        with db.connect() as conn:
            return conn.execute(
                """
                INSERT INTO task_categories (name, nkey) VALUES (%s, %s) RETURNING *
                """, (body.name, category_key(body.name)),
            ).fetchone()
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "task category name already exists") from exc


@router.put("/{category_id}", dependencies=[Depends(require_json)])
def update_category(category_id: ResourceID, body: CategoryWrite, db: DB):
    try:
        with db.connect() as conn:
            row = conn.execute(
                """
                UPDATE task_categories SET name = %s, nkey = %s
                WHERE id = %s RETURNING *
                """, (body.name, category_key(body.name), category_id),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "task category not found")
            return row
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "task category name already exists") from exc


@router.delete("/{category_id}", status_code=204)
def delete_category(category_id: ResourceID, db: DB):
    with db.connect() as conn:
        row = conn.execute(
            "DELETE FROM task_categories WHERE id = %s RETURNING id", (category_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "task category not found")
    return Response(status_code=204)
