"""Shared FastAPI request validation."""

from typing import Annotated

from fastapi import Depends, HTTPException, Path, Query, Request

from pentora.database import Database

MAX_ID = 2**63 - 1
ResourceID = Annotated[int, Path(ge=1, le=MAX_ID)]
Cursor = Annotated[int, Query(ge=0, le=MAX_ID)]
PageSize = Annotated[int, Query(ge=1, le=100)]


def require_json(request: Request):
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    if content_type.strip().lower() != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")


def database(request: Request):
    return request.app.state.database


DB = Annotated[Database, Depends(database)]
