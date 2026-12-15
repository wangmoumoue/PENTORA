"""Run graph consistency checks against a disposable PostgreSQL server."""

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from pentora.config import Settings
from pentora.database import Database
from pentora.server.app import create_app


def postgres_bin():
    if configured := os.environ.get("PENTORA_TEST_POSTGRES_BIN"):
        return Path(configured)
    if pg_ctl := shutil.which("pg_ctl"):
        return Path(pg_ctl).parent
    if package := find_spec("pgserver"):
        return Path(package.origin).parent / "pginstall" / "bin"
    pytest.skip("set PENTORA_TEST_POSTGRES_BIN to a PostgreSQL bin directory")


@pytest.fixture
def standalone_artex():
    binaries = postgres_bin()
    if not all((binaries / name).is_file() for name in ("initdb", "pg_ctl")):
        pytest.skip("PostgreSQL initdb and pg_ctl are required")

    with TemporaryDirectory(prefix="pentora-graph-") as directory:
        root = Path(directory)
        data = root / "data"

        def pg(command, *args):
            subprocess.run([binaries / command, "-D", data, *args], check=True, capture_output=True, text=True)

        def start():
            pg("pg_ctl", "-l", root / "server.log", "-o", f"-k {root} -c listen_addresses=''", "-w", "start")

        def restart():
            pg("pg_ctl", "-m", "immediate", "-w", "stop")
            start()

        pg("initdb", "-A", "trust", "--no-locale", "-E", "UTF8")
        start()
        try:
            dsn = make_conninfo(host=str(root), dbname="postgres")
            database = Database(dsn)
            settings = Settings(database_dsn=dsn, port=8787, log_level="INFO")
            yield database, settings, restart
        finally:
            if (data / "postmaster.pid").exists():
                pg("pg_ctl", "-m", "fast", "-w", "stop")


def concurrent_requests(count, operation):
    barrier = Barrier(count, timeout=10)

    def request(_):
        barrier.wait()
        return operation()

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(request, range(count)))


def test_graph_operations_remain_consistent_after_postgres_restart(standalone_artex):
    database, settings, restart = standalone_artex
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        assert client.get("/api/assets").json() == {"count": 0, "total": 0, "assets": []}
    with database.connect() as conn:
        counts = conn.execute("""
            SELECT
                (SELECT count(*) FROM pg_tables WHERE schemaname = 'public') AS tables,
                (SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public') AS fields,
                (SELECT count(*) FROM pg_indexes WHERE schemaname = 'public') AS indexes,
                (SELECT count(*) FROM schema_migrations) AS migrations
        """).fetchone()
        assert counts == {"tables": 36, "fields": 333, "indexes": 123, "migrations": 1}
        migration_rows = conn.execute(
            "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version",
        ).fetchall()
        started_at = conn.execute("SELECT pg_postmaster_start_time() AS ts").fetchone()["ts"]
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        task_response = client.post("/api/tasks", json={"goal": "inventory review", "description": "inventory"})
        assert task_response.status_code == 201, task_response.text
        task_id = task_response.json()["id"]
        url = f"/api/tasks/{task_id}/exploration"
        registrations = concurrent_requests(8, lambda: client.post("/api/assets", json={"assets": [
            {"type": "root_domain", "domain": "inventory.example.org"},
        ]}))
        assert all(response.status_code == 200 and response.json()["errors"] is None for response in registrations)
        asset_ids = {response.json()["results"][0]["id"] for response in registrations}
        assert len(asset_ids) == 1
        asset_id = asset_ids.pop()

        goal = client.post(f"{url}/nodes", json={"kind": "goal", "state": "open", "payload": {"summary": "inventory review"}})
        fact = client.post(f"{url}/nodes", json={
            "kind": "fact", "state": "confirmed", "payload": {"summary": "inventory entry"}, "anchor_asset_ids": [asset_id],
        })
        assert goal.status_code == fact.status_code == 201
        goal_id, fact_id = goal.json()["id"], fact.json()["id"]
        before = client.get(f"{url}/graph").json()

        failed_update = client.patch(f"{url}/nodes/{fact_id}", json={
            "state": "dismissed", "payload": {"summary": "must roll back"},
            "anchor_asset_ids": [asset_id, 2**63 - 1],
        })
        failed_insert = client.post(f"{url}/nodes", json={
            "kind": "fact", "state": "confirmed", "payload": {"summary": "must roll back"},
            "anchor_asset_ids": [asset_id, 2**63 - 1],
        })
        assert failed_update.status_code == failed_insert.status_code == 404
        assert client.get(f"{url}/graph").json() == before

        edge = {"src_id": fact_id, "rel": "proves", "dst_id": goal_id}
        edges = concurrent_requests(8, lambda: client.put(f"{url}/edges", json=edge))
        assert all(response.status_code == 200 and response.json() == edges[0].json() for response in edges)
        anchors = concurrent_requests(8, lambda: client.put(f"{url}/nodes/{goal_id}/anchors/{asset_id}", json={}))
        assert all(response.status_code == 200 and response.json() == anchors[0].json() for response in anchors)

        graph = client.get(f"{url}/graph").json()
        assert graph["edges"] == [edges[0].json()]
        assert graph["anchors"] == [
            {"node_id": node_id, "asset_id": asset_id, "type": "root_domain", "identifier": "inventory.example.org"}
            for node_id in (goal_id, fact_id)
        ]
        coverage = client.get(f"{url}/coverage").json()
        assert coverage == [{
            "asset_id": asset_id, "type": "root_domain", "identifier": "inventory.example.org",
            "task_linked": False, "node_count": 2, "covered": True,
        }]

        refs_url = f"/api/tasks/{task_id}/asset-refs"
        refs = client.get(refs_url, params={"asset_id": asset_id}).json()
        assert [fact["id"] for fact in refs["facts"]] == [fact_id]

    restart()
    with database.connect() as conn:
        assert conn.execute("SELECT pg_postmaster_start_time() AS ts").fetchone()["ts"] != started_at
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        restored_graph = client.get(f"{url}/graph")
        restored_coverage = client.get(f"{url}/coverage")
        assert restored_graph.status_code == restored_coverage.status_code == 200
        assert restored_graph.json() == graph
        assert restored_coverage.json() == coverage
        restored_refs = client.get(refs_url, params={"asset_id": asset_id})
        assert restored_refs.status_code == 200 and restored_refs.json() == refs
        restored_assets = client.get("/api/assets", params={"dsl": "domain==inventory.example.org"}).json()
        assert restored_assets["total"] == 1 and restored_assets["assets"][0]["id"] == asset_id
    with database.connect() as conn:
        assert conn.execute(
            "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version",
        ).fetchall() == migration_rows


def test_old_migration_ledger_is_rejected_without_changes(standalone_artex):
    database, _, _ = standalone_artex
    with database.connect() as conn:
        conn.execute("""
            CREATE TABLE schema_migrations (
                version integer PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("INSERT INTO schema_migrations (version) VALUES (30)")

    with pytest.raises(RuntimeError, match="explicit PENTORA MVP schema upgrade"):
        database.initialize()

    with database.connect() as conn:
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [{"version": 30}]
        assert conn.execute("SELECT to_regclass('public.assets') AS assets").fetchone()["assets"] is None
