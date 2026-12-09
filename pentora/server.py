"""FastAPI endpoints for the local task registry."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from .agents.providers.deepseek import build_provider
from .agents.providers.pool import LLMPool
from .agents.providers.recording import RecordingProvider
from .agents.routes import router as agent_router
from .agents.engine import TaskSupervisor
from .governance.routes import router as target_approval_router
from .governance.targets import router as target_scope_router
from .graphs.exploration.routes import router as exploration_router
from .graphs.asset.routes import router as asset_graph_router
from .collaboration.routes import router as collaboration_router
from .config import Settings
from .database import Database
from .tasks.service import InvalidTransition, TaskNotFound, TaskService
from .evidence.routes import router as evidence_router
from .findings.routes import router as findings_router
from .tasks.categories import router as task_category_router
from .tasks.routes import router as task_router
from .tools.catalog import seed_catalog
from .tools.routes import router as offline_tools_router
from .web.routes import router as platform_router

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, provider=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings.load()
        database = Database(config.database_dsn)

        def initialize_database():
            with database.connect() as conn:
                artex_ledger = conn.execute("""
                    SELECT count(*) = 2 AS present
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'schema_migrations'
                      AND column_name IN ('name', 'checksum')
                """).fetchone()["present"]
            if artex_ledger:
                return True
            database.initialize()
            with database.connect() as conn:
                seed_catalog(conn)

        artex_ledger = await run_in_threadpool(initialize_database)
        app.state.database = database
        app.state.tasks = TaskService(database)
        if artex_ledger:
            logger.info("PostgreSQL ready for the Asset Graph API")
            yield
            return
        raw_llm = provider if provider is not None else build_provider(config)
        app.state.llm = RecordingProvider(database, LLMPool([raw_llm])) if raw_llm else None
        app.state.supervisor = TaskSupervisor(database, app.state.llm)
        await run_in_threadpool(app.state.supervisor.recover)
        logger.info("PostgreSQL schema ready")
        try:
            yield
        finally:
            await run_in_threadpool(app.state.supervisor.shutdown)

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

    app.include_router(task_router)
    app.include_router(task_category_router)
    app.include_router(asset_graph_router)
    app.include_router(exploration_router)
    app.include_router(offline_tools_router)
    app.include_router(evidence_router)
    app.include_router(findings_router)
    app.include_router(target_approval_router)
    app.include_router(target_scope_router)
    app.include_router(agent_router)
    app.include_router(collaboration_router)
    app.include_router(platform_router)

    web_dir = Path(__file__).parent.parent / "frontend" / "dist"
    app.mount("/ui", StaticFiles(directory=web_dir, html=True), name="ui")

    @app.get("/", include_in_schema=False)
    def index():
        return RedirectResponse("/ui/")

    return app
