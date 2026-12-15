"""FastAPI endpoints for the local task registry."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

import psycopg
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from pentora.server.target_approvals import router as target_approval_router
from pentora.server.targets import router as target_scope_router
from pentora.server.goals import router as goal_router
from pentora.server.exploration_read import router as exploration_read_router
from pentora.server.exploration import router as exploration_router
from pentora.server.assets import router as asset_graph_router
from pentora.server.reports import router as collaboration_router
from pentora.config import Settings
from pentora.database import Database
from pentora.tasks.manager import TaskManager
from pentora.tasks.service import InvalidTransition, TaskNotFound
from pentora.server.evidence import router as evidence_router
from pentora.server.findings import router as findings_router
from pentora.server.task_categories import router as task_category_router
from pentora.server.tasks import router as task_router
from pentora.server.tools import router as offline_tools_router
from pentora.server.platform import router as platform_router

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, *, engine=None, agent=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings.load()
        database = Database(config.database_dsn)

        await run_in_threadpool(database.initialize)
        app.state.database = database
        manager = TaskManager(database, engine=engine, agent=agent)
        app.state.tasks = manager
        await run_in_threadpool(manager.recover)
        logger.info("PostgreSQL ready with the PENTORA schema")

        async def reconcile_tasks():
            while True:
                await asyncio.sleep(1)
                try:
                    await run_in_threadpool(manager.reconcile)
                except psycopg.Error:
                    logger.exception("task reconciliation failed")

        reconciliation = asyncio.create_task(reconcile_tasks())
        try:
            yield
        finally:
            reconciliation.cancel()
            with suppress(asyncio.CancelledError):
                await reconciliation

    app = FastAPI(title="PENTORA", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        if request.method == "POST" and request.url.path == "/api/tasks":
            for error in exc.errors():
                if error["type"] == "json_invalid":
                    body = exc.body
                    position = error["loc"][-1]
                    reason = error["ctx"]["error"]
                    if position >= len(body.rstrip()) or reason.startswith("Unterminated string"):
                        reason = "unexpected EOF"
                    return JSONResponse({"error": f"bad json: {reason}"}, status_code=400)
        return await request_validation_exception_handler(request, exc)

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

    app.include_router(task_router)
    app.include_router(task_category_router)
    app.include_router(asset_graph_router)
    app.include_router(exploration_router)
    app.include_router(exploration_read_router)
    app.include_router(goal_router)
    app.include_router(offline_tools_router)
    app.include_router(evidence_router)
    app.include_router(findings_router)
    app.include_router(target_approval_router)
    app.include_router(target_scope_router)
    app.include_router(collaboration_router)
    app.include_router(platform_router)

    return app
