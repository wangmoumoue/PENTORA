"""FastAPI endpoints for the local task registry."""

import logging
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from .api import Cursor, PageSize, ResourceID, require_json
from .graphs.exploration.routes import router as exploration_router
from .graphs.asset.routes import router as asset_graph_router
from .config import Settings
from .database import Database
from .tasks.service import InvalidTransition, TaskNotFound, TaskService

logger = logging.getLogger(__name__)
class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    goal: str
    scope: str
    description: str = ""


class TaskControl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["start", "pause", "resume", "stop"]


def task_service(request: Request) -> TaskService:
    return request.app.state.tasks


Tasks = Annotated[TaskService, Depends(task_service)]


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings.load()
        database = Database(config.database_dsn)
        await run_in_threadpool(database.initialize)
        app.state.database = database
        app.state.tasks = TaskService(database)
        logger.info("PostgreSQL schema ready")
        yield

    app = FastAPI(title="PENTORA", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.exception_handler(TaskNotFound)
    async def missing_task(request: Request, exc: TaskNotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(InvalidTransition)
    async def invalid_transition(request: Request, exc: InvalidTransition):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(psycopg.OperationalError)
    async def database_unavailable(request: Request, exc: psycopg.OperationalError):
        logger.error("task database unavailable")
        return JSONResponse({"detail": "task database unavailable"}, status_code=503)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/tasks", status_code=201, dependencies=[Depends(require_json)])
    def create_task(body: TaskCreate, tasks: Tasks):
        try:
            return tasks.create(body.model_dump())
        except UnicodeEncodeError as exc:
            raise HTTPException(422, "task fields must contain valid Unicode") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/tasks")
    def list_tasks(tasks: Tasks, after_id: Cursor = 0, limit: PageSize = 50):
        return tasks.list(after_id, limit)

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: ResourceID, tasks: Tasks):
        return tasks.get(task_id)

    @app.post("/api/tasks/{task_id}/control", dependencies=[Depends(require_json)])
    def control_task(task_id: ResourceID, body: TaskControl, tasks: Tasks):
        return tasks.control(task_id, body.action)

    @app.get("/api/tasks/{task_id}/activity")
    def task_activity(task_id: ResourceID, tasks: Tasks, after_id: Cursor = 0, limit: PageSize = 50):
        return tasks.activity(task_id, after_id, limit)

    app.include_router(asset_graph_router)
    app.include_router(exploration_router)
    return app
