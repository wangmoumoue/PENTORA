import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from fake_agent_provider import FakeAgentProvider
from pentora.config import Settings
from pentora.server import create_app


def _test_dsn():
    dsn = os.environ.get("PENTORA_TEST_PG_DSN")
    if dsn:
        return dsn
    try:
        return Settings.load().database_dsn
    except Exception as exc:  # pragma: no cover - configuration dependent
        pytest.skip(f"set PENTORA_TEST_PG_DSN: {exc}")


@pytest.fixture(scope="session")
def database_dsn():
    base = _test_dsn()
    name = f"pentora_test_{uuid.uuid4().hex[:10]}"
    info = psycopg.conninfo.conninfo_to_dict(base)
    admin_dsn = psycopg.conninfo.make_conninfo(**{**info, "dbname": "postgres"})
    dsn = psycopg.conninfo.make_conninfo(**{**info, "dbname": name})
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield dsn
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                (name,),
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


@pytest.fixture
def client(database_dsn):
    # Deterministic chat provider: PlannerAgent/WorkerAgent need chat, not the
    # legacy one-shot completion API.
    settings = Settings(database_dsn=database_dsn, port=8787, log_level="INFO", log_format="text")
    with TestClient(
        create_app(settings, provider=FakeAgentProvider()),
        base_url="http://127.0.0.1",
    ) as test_client:
        yield test_client


def create_task(client, *, name=None, environment="lab", environment_config=None):
    response = client.post(
        "/api/tasks",
        json={
            "name": name or f"task-{uuid.uuid4().hex[:8]}",
            "goal": "exercise the PENTORA API",
            "scope": "authorized local lab",
            "environment": environment,
            "environment_config": environment_config or {},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_company(client, name=None):
    response = client.post("/api/companies", json={"name": name or f"company-{uuid.uuid4().hex[:8]}"})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def artex_task(client, database_dsn):
    """Seed a task for graph API tests independently of the legacy task API."""
    with psycopg.connect(database_dsn) as conn:
        exploration_id = conn.execute(
            "INSERT INTO explorations(goal) VALUES ('graph API fixture') RETURNING id",
        ).fetchone()[0]
        task_id = conn.execute(
            "INSERT INTO tasks(description, goal, exploration_id) VALUES ('','graph API fixture',%s) RETURNING id",
            (exploration_id,),
        ).fetchone()[0]
    return {"id": task_id}
