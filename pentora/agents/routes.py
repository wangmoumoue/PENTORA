"""HTTP endpoints for Goals, Planner, Worker, Main Agent and Engine."""

from dataclasses import asdict, is_dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field

from ..api import DB, Cursor, PageSize, ResourceID, require_json
from ..graphs.common import Label, PositiveID, RequestBody
from .engine import ProviderUnavailable, SupervisorBusy, TaskNotRunning
from .service import AgentService, AgentStateError

router = APIRouter(prefix="/api/tasks/{task_id}/agents", tags=["Agents"])
JSON = [Depends(require_json)]


class WorkerRequest(RequestBody):
    owner: Label = "worker-1"
    intent_id: PositiveID | None = None
    retries: Annotated[int, Field(ge=0, le=3)] = 0


class RoundRequest(RequestBody):
    max_workers: Annotated[int, Field(ge=1, le=8)] = 2
    retries: Annotated[int, Field(ge=0, le=3)] = 0


class RunRequest(RequestBody):
    max_rounds: Annotated[int, Field(ge=1, le=1000)] = 100
    max_workers: Annotated[int, Field(ge=1, le=8)] = 2
    retries: Annotated[int, Field(ge=0, le=3)] = 0


class MessageRequest(RequestBody):
    message: Annotated[str, Field(min_length=1, max_length=4000)]


def service(request: Request, db: DB):
    return AgentService(db, getattr(request.app.state, "llm", None))


def _jsonable(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def _handle(call):
    try:
        return _jsonable(call())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except AgentStateError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/status")
def agent_status(task_id: ResourceID, request: Request, db: DB):
    return _handle(lambda: service(request, db).status(task_id))


@router.post("/goals", dependencies=JSON)
def goals(task_id: ResourceID, request: Request, db: DB):
    return _handle(lambda: service(request, db).goals(task_id))


@router.post("/plan", dependencies=JSON)
def plan(task_id: ResourceID, request: Request, db: DB):
    return _handle(lambda: service(request, db).plan(task_id))


@router.post("/worker", dependencies=JSON)
def worker(task_id: ResourceID, body: WorkerRequest, request: Request, db: DB):
    return _handle(lambda: service(request, db).worker(task_id, body.owner, body.intent_id))


@router.post("/round", dependencies=JSON)
def round_run(task_id: ResourceID, body: RoundRequest, request: Request, db: DB):
    return _handle(lambda: service(request, db).round(task_id, body.max_workers, body.retries))


@router.post("/run", status_code=202, dependencies=JSON)
def run(task_id: ResourceID, body: RunRequest, request: Request, db: DB):
    supervisor = getattr(request.app.state, "supervisor", None)
    if supervisor is None:
        # Kept for callers that build the app without the resident supervisor
        # (for example a narrow unit test).  The normal server always has one.
        return _handle(
            lambda: service(request, db).run(
                task_id, body.max_rounds, body.max_workers, body.retries,
            ),
        )
    try:
        run = supervisor.ensure(
            task_id,
            max_workers=body.max_workers,
            max_rounds=body.max_rounds,
            retries=body.retries,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TaskNotRunning as exc:
        raise HTTPException(409, str(exc)) from exc
    except SupervisorBusy as exc:
        raise HTTPException(429, str(exc)) from exc
    except ProviderUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"accepted": True, "run": _jsonable(run)}


@router.post("/message", dependencies=JSON)
def message(task_id: ResourceID, body: MessageRequest, request: Request, db: DB):
    return _handle(lambda: service(request, db).message(task_id, body.message))


@router.get("/events")
def events(task_id: ResourceID, request: Request, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _handle(lambda: service(request, db).events(task_id, after_id, limit))


@router.get("/runs")
def runs(task_id: ResourceID, request: Request, db: DB, after_id: Cursor = 0, limit: PageSize = 50):
    return _handle(lambda: service(request, db).runs(task_id, after_id, limit))
