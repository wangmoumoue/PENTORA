"""Authorized target import and scope matching endpoints."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, ValidationError

from pentora.tasks.access import require_task
from pentora.graphs.asset.models import public_label
from pentora.server.api import DB, ResourceID, require_json
from pentora.graphs.asset.models import ScopeWrite
from pentora.graphs.asset.scope import ScopeStore
from pentora.graphs.common import Description, RequestBody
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
        require_task(conn, task_id, writable=True)
        store = ScopeStore(db, company=False)
        for raw in body.targets:
            try:
                target = parse_target(raw)
                # 无法表达路径级授权，要求用户改用明确的主机或网络范围。
                if target.kind == "url":
                    raise ValueError("explicit host required")
                kind = "subdomain" if target.kind == "domain" else target.kind
                scope = ScopeWrite(kind=kind, value=target.value, reason=body.reason)
                rows.append(ScopeStore.present(store.save_in(
                    conn, task_id, scope, source=body.source,
                    approved_by_operator=body.source == "manual",
                )))
            except (ValueError, ValidationError):
                raise HTTPException(422, "invalid target; specify an exact host, IP or CIDR") from None
    return {"task_id": task_id, "count": len(rows), "targets": rows}


@router.post("/{task_id}/scope/check", dependencies=[Depends(require_json)])
def check_scope(task_id: ResourceID, body: ScopeCheck, db: DB):
    try:
        targets = [parse_target(raw) for raw in body.targets]
    except ValueError:
        raise HTTPException(422, "invalid target") from None
    with db.connect() as conn:
        require_task(conn, task_id)
        decisions = evaluate_targets(load_scope_rules(conn, task_id), targets)
    for item in decisions:
        item["value"] = public_label(item["value"])
    return {"task_id": task_id, "allowed": all(d["allowed"] for d in decisions), "targets": decisions}
