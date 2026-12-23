"""FastAPI endpoints for the local task registry."""

import logging
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from pentora.server.target_approvals import router as target_approval_router
from pentora.server.targets import router as target_scope_router
from pentora.server.goals import router as goal_router
from pentora.server.exploration_read import router as exploration_read_router
from pentora.server.exploration import router as exploration_router
from pentora.server.assets import router as asset_graph_router
from pentora.graphs.exploration.service import ExplorationService
from pentora.findings.service import FindingService
from pentora.config import Settings
from pentora.database import Database
from pentora.tasks.lifecycle import Conflict, ExecutionError, InvalidConfiguration, TaskNotFound, UnauthorizedScope
from pentora.server.engine import assemble_engine
from pentora.tasks.repository import TaskRepository
from pentora.tasks.service import TaskService
from pentora.server.evidence import router as evidence_router
from pentora.server.findings import router as findings_router
from pentora.server.task_categories import router as task_category_router
from pentora.server.tasks import router as task_router
from pentora.server.platform import router as platform_router

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, *, engine_config=None, agent_factory=None, goals_factory=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings.load()
        database = Database(config.database_dsn)

        await run_in_threadpool(database.initialize)
        app.state.database = database
        graph = ExplorationService(database)
        app.state.exploration = graph
        app.state.findings = FindingService(database, graph)
        repository = TaskRepository(database, graph)
        # 工厂到启动任务时才调用，此时应用唯一的任务服务已构造完成。
        if agent_factory and goals_factory:
            raise ValueError("conflicting agent factories")
        engine, manager = assemble_engine(database, graph, repository, engine_config, agent_factory,
                                          goals_factory=goals_factory, tasks=lambda: service)
        app.state.engine = engine
        app.state.assets = engine.asset_service
        service = TaskService(repository, manager)
        app.state.tasks = service
        await run_in_threadpool(service.recover)
        logger.info("PostgreSQL ready with the PENTORA schema")
        try:
            yield
        finally:
            try:
                await run_in_threadpool(service.close)
            finally:
                await run_in_threadpool(engine.close)

    app = FastAPI(title="PENTORA", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        # 不向客户端回显原始请求内容或校验上下文。
        module = getattr(request.scope.get("endpoint"), "__module__", "")
        if module in {"pentora.server.assets", "pentora.server.target_approvals",
                      "pentora.server.targets", "pentora.server.exploration",
                      "pentora.server.exploration_read", "pentora.server.goals", "pentora.server.findings", "pentora.server.tasks"}:
            return JSONResponse({"detail": "invalid request"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(UnauthorizedScope)
    async def denied(request: Request, exc: UnauthorizedScope):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(InvalidConfiguration)
    async def invalid_config(request: Request, exc: InvalidConfiguration):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(ExecutionError)
    async def execution_failed(request: Request, exc: ExecutionError):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.exception_handler(TaskNotFound)
    async def missing_task(request: Request, exc: TaskNotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def invalid_transition(request: Request, exc: Conflict):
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
    app.include_router(evidence_router)
    app.include_router(findings_router)
    app.include_router(target_approval_router)
    app.include_router(target_scope_router)
    app.include_router(platform_router)

    return app
