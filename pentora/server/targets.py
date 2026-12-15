"""Authorized target import and scope matching endpoints."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, ValidationError

from ipaddress import ip_address
from urllib.parse import urlsplit

from pentora.server.api import DB, ResourceID, require_json
from pentora.graphs.asset.models import ScopeWrite
from pentora.graphs.asset.scope import ScopeStore
from pentora.graphs.common import Description, RequestBody
from pentora.tasks.service import TaskService
from pentora.governance.access import evaluate_targets, load_scope_rules, parse_target

router = APIRouter(prefix="/api/tasks", tags=["Target Scope"])


class TargetImport(RequestBody):
    targets: Annotated[list[str], Field(min_length=1, max_length=500)]
    reason: Description = ""
    source: Literal["manual", "agent", "auto"] = "manual"


class ScopeCheck(RequestBody):
    targets: Annotated[list[str], Field(min_length=1, max_length=500)]


@router.post("/{task_id}/targets/import", dependencies=[Depends(require_json)])
def import_targets(task_id: ResourceID, body: TargetImport, db: DB):
    rows = []
    with db.connect() as conn:
        TaskService.read_task(conn, task_id)
        store = ScopeStore(db, company=False)
        for raw in body.targets:
            try:
                target = parse_target(raw)
                if target.kind == "url":
                    host = urlsplit(target.value).hostname
                    if host is None:
                        raise ValueError("url has no hostname")
                    try:
                        ip_address(host)
                    except ValueError:
                        kind, value = "subdomain", host
                    else:
                        kind, value = "ip", host
                elif target.kind == "domain":
                    kind, value = "root_domain", target.value
                else:
                    kind, value = target.kind, target.value
                scope = ScopeWrite(kind=kind, value=value, reason=body.reason)
            except (ValueError, ValidationError) as exc:
                raise HTTPException(422, f"invalid target {raw!r}") from exc
            rows.append(ScopeStore.present(store.save_in(
                conn, task_id, scope, source=body.source,
                approved_by_operator=body.source == "manual",
            )))
    return {"task_id": task_id, "count": len(rows), "targets": rows}


@router.post("/{task_id}/scope/check", dependencies=[Depends(require_json)])
def check_scope(task_id: ResourceID, body: ScopeCheck, db: DB):
    try:
        targets = [parse_target(raw) for raw in body.targets]
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with db.connect() as conn:
        TaskService.read_task(conn, task_id)
        decisions = evaluate_targets(load_scope_rules(conn, task_id), targets)
    return {"task_id": task_id, "allowed": all(d["allowed"] for d in decisions), "targets": decisions}
