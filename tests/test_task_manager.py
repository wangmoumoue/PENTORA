from psycopg.types.json import Jsonb

from pentora.database import Database
from pentora.tasks.execution import TemporaryEngine
from pentora.tasks.manager import TaskManager


class RecordingEngine(TemporaryEngine):
    def __init__(self):
        self.calls = []

    def run(self, task_id):
        self.calls.append(("run", task_id))

    def pause(self, task_id):
        self.calls.append(("pause", task_id))

    def cancel(self, task_id):
        self.calls.append(("cancel", task_id))


def test_fifo_admission_survives_manager_recovery(database_dsn):
    database = Database(database_dsn)
    database.initialize()
    engine = RecordingEngine()
    manager = TaskManager(database, engine=engine)
    with database.connect() as conn:
        existing = len(manager._candidates(conn, False))
        conn.execute(
            "INSERT INTO settings(key, value) VALUES "
            "('task_concurrency_enabled', 'true'), ('task_concurrency_limit', %s)",
            (str(existing + 1),),
        )
    tasks = []
    try:
        for name in ("first", "second", "third"):
            tasks.append(manager.create({"name": name, "goal": "Review local inventory"}))
        first, second, third = [task["id"] for task in tasks]
        assert [task["queued"] for task in tasks] == [False, True, True]
        assert ("run", second) not in engine.calls

        with database.connect() as conn:
            conn.execute(
                "INSERT INTO activity_outbox(exploration_id, payload) VALUES (%s, %s)",
                (tasks[0]["exploration_id"], Jsonb({"kind": "text", "summary": "recovered activity"})),
            )
        restarted_engine = RecordingEngine()
        restarted = TaskManager(database, engine=restarted_engine)
        restarted.recover()
        assert ("run", first) in restarted_engine.calls
        with database.connect() as conn:
            assert conn.execute(
                "SELECT count(*) AS total FROM activity WHERE exploration_id = %s "
                "AND summary = 'recovered activity'", (tasks[0]["exploration_id"],),
            ).fetchone()["total"] == 1
        assert ("run", second) not in restarted_engine.calls

        restarted.control(first, "pause")
        assert restarted.get(second)["queued"] is False
        assert restarted.get(third)["queued"] is True
        assert ("pause", first) in restarted_engine.calls
        assert ("run", second) in restarted_engine.calls

        restarted.control(second, "stop")
        assert restarted.get(third)["queued"] is False
        assert ("cancel", second) in restarted_engine.calls
        assert ("run", third) in restarted_engine.calls
    finally:
        with database.connect() as conn:
            conn.execute("DELETE FROM settings WHERE key IN ('task_concurrency_enabled', 'task_concurrency_limit')")
        for task in tasks:
            manager.delete(task["id"])


def test_timeout_and_explicit_extension(database_dsn):
    database = Database(database_dsn)
    database.initialize()
    engine = RecordingEngine()
    manager = TaskManager(database, engine=engine)
    task = manager.create({"goal": "Review local inventory", "timeout_seconds": 60})
    task_id = task["id"]
    try:
        result = manager.extend(task_id, 30)
        assert result["timeout_seconds"] == 90
        assert result["deadline_at"] > int(task["deadline_at"].timestamp())
        with database.connect() as conn:
            conn.execute("UPDATE tasks SET deadline_at = now() - interval '1 second' WHERE id = %s", (task_id,))
        manager.reconcile()
        assert manager.get(task_id)["status"] == "timeout"
        assert ("cancel", task_id) in engine.calls
    finally:
        manager.delete(task_id)


def test_batch_control_normalizes_ids_and_keeps_item_errors(client, artex_task):
    task_id = artex_task["id"]
    response = client.post("/api/tasks/control/batch", json={
        "task_ids": ["0" + task_id, task_id, "bad", str(2**63 - 1)],
        "action": "pause",
    })
    assert response.status_code == 200
    assert response.json()["items"] == [
        {"id": task_id, "ok": True, "status": "paused"},
        {"id": "bad", "ok": False, "error": "bad task id"},
        {"id": str(2**63 - 1), "ok": False, "error": "task not found"},
    ]
