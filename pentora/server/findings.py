"""Task-scoped finding, evidence and retest API."""

from fastapi import APIRouter, Depends, HTTPException

from pentora.server.api import DB, Cursor, PageSize, ResourceID, require_json
from pentora.findings.models import (
    FindingEvidenceWrite,
    FindingRetestWrite,
    FindingStatus,
    FindingUpdate,
    FindingVerification,
    FindingWrite,
    VerificationStatus,
)
from pentora.findings.retester import Retester
from pentora.findings.service import FindingService

router = APIRouter(prefix="/api/tasks/{task_id}/findings", tags=["Findings"])
JSON = [Depends(require_json)]


def service(db: DB):
    return FindingService(db)


def _call(call):
    try:
        return call()
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("")
def list_findings(
    task_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50,
    status: FindingStatus | None = None, verification_status: VerificationStatus | None = None,
):
    return _call(lambda: service(db).list(
        task_id, after_id, limit, status, verification_status,
    ))


@router.post("", status_code=201, dependencies=JSON)
def create_finding(task_id: ResourceID, body: FindingWrite, db: DB):
    return _call(lambda: service(db).create(task_id, body))


@router.get("/{finding_id}")
def get_finding(task_id: ResourceID, finding_id: ResourceID, db: DB):
    return _call(lambda: service(db).get(task_id, finding_id))


@router.put("/{finding_id}", dependencies=JSON)
def update_finding(task_id: ResourceID, finding_id: ResourceID, body: FindingUpdate, db: DB):
    return _call(lambda: service(db).update(task_id, finding_id, body))


@router.post("/{finding_id}/verify", dependencies=JSON)
def verify_finding(task_id: ResourceID, finding_id: ResourceID, body: FindingVerification, db: DB):
    return _call(lambda: service(db).verify(task_id, finding_id, body.decision, body.reason))


@router.get("/{finding_id}/evidence")
def list_evidence(task_id: ResourceID, finding_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _call(lambda: service(db).list_evidence(task_id, finding_id, after_id, limit))


@router.post("/{finding_id}/evidence", status_code=201, dependencies=JSON)
def bind_evidence(task_id: ResourceID, finding_id: ResourceID, body: FindingEvidenceWrite, db: DB):
    return _call(lambda: service(db).bind_evidence(task_id, finding_id, body))


@router.post("/{finding_id}/retest")
def run_retest(task_id: ResourceID, finding_id: ResourceID, db: DB):
    return _call(lambda: Retester(db).run(task_id, finding_id))


@router.get("/{finding_id}/retests")
def list_retests(task_id: ResourceID, finding_id: ResourceID, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _call(lambda: service(db).list_retests(task_id, finding_id, after_id, limit))


@router.post("/{finding_id}/retests", status_code=201, dependencies=JSON)
def create_retest(task_id: ResourceID, finding_id: ResourceID, body: FindingRetestWrite, db: DB):
    return _call(lambda: service(db).create_retest(task_id, finding_id, body))
