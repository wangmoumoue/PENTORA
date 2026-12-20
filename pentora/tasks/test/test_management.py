from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest

from pentora.tasks.models import TaskCreateRequest, TaskStatus
from pentora.tasks.runtime import TaskRuntime

URL = "/api/tasks"
RULE = {"kind": "subdomain", "value": "lab.example.org"}


def create(client, **values):
    response = client.post(URL, json={"goal": "review", "scope": [RULE], **values})
    assert response.status_code == 201, response.text
    return URL + "/" + str(response.json()["id"])


def wait_for(client, url, expected):
    until = monotonic() + 4
    while monotonic() < until:
        result = client.get(url).json()
        if result["status"] == expected:
            return result
        sleep(.02)
    pytest.fail(str(result))


def test_create_edit_and_soft_delete(client):
    url = create(client, constraints=[{"kind": "deny", "text": "no changes"}])
    task = client.get(url).json()
    assert task["status"] == "created" and task["run_id"] is None
    assert task["constraints"][0]["kind"] == "deny"
    assert task["scope"][0]["approved_by_operator"]
    assert client.patch(url, json={"description": "new", "name": "edited"}).json()["name"] == "edited"
    assert client.patch(url, json={"status": "running"}).status_code == 422
    assert client.get(URL, params={"after_id": task["id"]-1, "limit": 1,
                                   "status": "created"}).json()[0]["id"] == task["id"]
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404
    with client.app.state.database.connect() as conn:
        assert conn.execute("SELECT deleted_at FROM tasks WHERE id=%s", (task["id"],)).fetchone()["deleted_at"]
        assert conn.execute("SELECT id FROM exploration_nodes WHERE exploration_id=%s AND state='origin'",
                            (task["exploration_id"],)).fetchone()


def test_transaction_rollback(client, monkeypatch):
    service = client.app.state.tasks
    def fail(*args):
        raise RuntimeError("audit failure")
    def counts():
        with service.repo.transaction() as conn:
            return [conn.execute("SELECT count(*) n FROM " + table).fetchone()["n"]
                    for table in ("tasks", "explorations", "exploration_nodes", "task_scope")]
    before = counts()
    monkeypatch.setattr(service.repo, "audit", fail)
    with pytest.raises(RuntimeError, match="audit failure"):
        service.create(TaskCreateRequest(goal="review", scope=[RULE]))
    assert counts() == before


def test_scope_and_input_validation(client):
    for rule in [{"kind": "ip", "value": "oops"}, {"kind": "root_domain", "value": "api.example.com"}]:
        assert client.post(URL, json={"goal": "x", "scope": [rule]}).status_code == 422
    url = create(client, scope=[])
    assert client.post(url + "/start").status_code == 403
    assert client.get(url + "/activity").json()[-1]["is_error"]
    assert client.get(url).json()["run_id"] is None
    assert client.post(URL, json={"goal": "x", "llm_profile_id": 999999}).status_code == 422


def test_concurrent_start_requests_allow_only_one_active_task(client):
    """多个请求同时启动任务时，只有一个请求能获得运行名额，其余请求直接拒绝。"""
    a, b = create(client), create(client)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda url: client.post(url + "/start"), [a, b, a, b]))
    assert sorted(r.status_code for r in results) == [200, 409, 409, 409]
    start = next(r.json() for r in results if r.status_code == 200)
    url = URL + "/" + str(start["id"])
    other = b if url == a else a
    assert client.post(url + "/pause").json()["status"] == "paused"
    assert client.post(url + "/pause").status_code == 409
    assert client.post(other + "/start").status_code == 409
    resumed = client.post(url + "/resume").json()
    assert (resumed["run_id"], resumed["exploration_id"]) == (start["run_id"], start["exploration_id"])
    assert client.post(url + "/stop", json={"reason": "user request"}).json()["status"] == "stopped"
    assert client.get(url).json()["end_reason"] == "user request"
    assert client.post(other + "/start").status_code == 200
    rt = client.app.state.tasks.manager.active_runtime
    assert client.delete(other).status_code == 204
    assert not rt.handle.is_alive() and client.app.state.tasks.manager.active_runtime is None


def test_timeout_excludes_pause(client):
    url = create(client, timeout_seconds=1)
    start = client.post(url + "/start").json()
    assert client.post(url + "/pause").status_code == 200
    sleep(1.05)
    assert client.get(url).json()["status"] == "paused"
    result = client.post(url + "/resume").json()
    assert result["deadline_at"] > start["deadline_at"]
    assert wait_for(client, url, "timeout")["completed_at"]


@pytest.mark.parametrize("result", [TaskStatus.COMPLETED, TaskStatus.FAILED])
@pytest.mark.usefixtures("simulated_executor")
def test_executor_result(client, result):
    url = create(client)
    started = client.post(url + "/start").json()
    service = client.app.state.tasks
    rt = service.manager.active_runtime
    rt.control.finish(result)
    wait_for(client, url, result)
    service.feedback(started["id"], rt.run_id, TaskStatus.TIMEOUT)
    assert client.get(url).json()["status"] == result
    assert not service.manager.active_runtime


def test_failed_start(client):
    def broken(*args):
        raise RuntimeError("assembly failed")
    service = client.app.state.tasks
    service.manager.runtime_factory = broken
    url = create(client)
    assert client.post(url + "/start").status_code == 503
    assert client.get(url).json()["status"] == "failed"
    assert service.manager.active_runtime is None
    assert client.get(url + "/activity").json()[-1]["is_error"]


def test_orphan_and_manual_resume(client):
    url = create(client)
    task = client.get(url).json()
    service = client.app.state.tasks
    with service.repo.transaction() as conn:
        conn.execute("UPDATE tasks SET status='running' WHERE id=%s", (task["id"],))
        old = conn.execute("INSERT INTO agent_runs(task_id,state) VALUES (%s,'running') RETURNING id",
                           (task["id"],)).fetchone()["id"]
    service.recover()
    service.recover()
    assert service.manager.active_runtime is None
    assert client.get(url).json()["status"] == "interrupted"
    assert client.post(url + "/start").status_code == 409
    result = client.post(url + "/resume").json()
    assert result["run_id"] != old and result["exploration_id"] == task["exploration_id"]
    service.feedback(task["id"], old, TaskStatus.FAILED)
    assert client.get(url).json()["status"] == "running"


def test_start_rollback_and_unconfirmed_pause(client, monkeypatch):
    service = client.app.state.tasks
    url = create(client)
    task_id = client.get(url).json()["id"]
    def fail(*args):
        raise RuntimeError("commit path failed")

    with monkeypatch.context() as patch:
        patch.setattr(service.repo, "audit", fail)
        with pytest.raises(RuntimeError, match="commit path"):
            service.control(task_id, "start")
    assert service.manager.active_runtime is None
    assert client.get(url).json()["status"] == "created"
    assert client.post(url + "/start").status_code == 200
    rt = service.manager.active_runtime
    monkeypatch.setattr(rt.control, "pause", lambda: None)
    assert client.post(url + "/pause").status_code == 503
    assert client.get(url).json()["status"] == "running"
    assert client.get(url + "/activity").json()[-1]["is_error"]


def test_revoke_while_paused(client):
    url = create(client)
    scope_id = client.get(url).json()["scope"][0]["id"]
    assert client.post(url + "/start").status_code == 200
    assert client.post(url + "/pause").status_code == 200
    assert client.delete(url + f"/scope/{scope_id}").status_code == 204
    assert client.post(url + "/resume").status_code == 403
    assert client.get(url).json()["status"] == "paused"


def test_lifespan_shutdown_and_restart(database_dsn):
    from fastapi.testclient import TestClient
    from pentora.config import Settings
    from pentora.server.app import create_app

    settings = Settings(database_dsn=database_dsn, port=8787, log_level="INFO", log_format="text")
    with TestClient(create_app(settings), base_url="http://localhost") as first:
        url = create(first)
        start = first.post(url + "/start").json()
        handle = first.app.state.tasks.manager.active_runtime.handle
        first.post(url + "/pause").raise_for_status()
    assert not handle.is_alive()
    with TestClient(create_app(settings), base_url="http://localhost") as second:
        assert second.app.state.tasks.manager.active_runtime is None
        assert second.get(url).json()["status"] == "interrupted"
        resumed = second.post(url + "/resume").json()
        assert resumed["run_id"] != start["run_id"]
        assert resumed["first_run_at"] == start["first_run_at"]
        assert second.post(url + "/stop", json={"reason": "finished"}).status_code == 200
        with second.app.state.database.connect() as conn:
            rows = conn.execute(
                "SELECT state,finished_at FROM agent_runs WHERE task_id=%s ORDER BY id", (start["id"],)
            ).fetchall()
        assert [r["state"] for r in rows] == ["interrupted", "stopped"]
        assert all(r["finished_at"] for r in rows)


def test_start_failure_releases_partially_started_executor(client):
    service = client.app.state.tasks
    handles = []

    def factory(*args):
        runtime = TaskRuntime.simulated(*args)
        start = runtime.control.start

        def broken_start():
            handles.append(start())
            raise RuntimeError("executor failed during startup")

        runtime.control.start = broken_start
        return runtime

    service.manager.runtime_factory = factory
    url = create(client)
    assert client.post(url + "/start").status_code == 503
    assert not handles[0].is_alive()
    assert service.manager.active_runtime is None
    task = client.get(url).json()
    assert task["status"] == "failed" and task["first_run_at"] is None
    with service.repo.transaction() as conn:
        run = conn.execute("SELECT * FROM agent_runs WHERE id=%s", (task["run_id"],)).fetchone()
        assert run["state"] == "failed" and run["finished_at"] and run["error"]


def test_delete_requires_confirmed_stop(client, monkeypatch):
    url = create(client)
    client.post(url + "/start").raise_for_status()
    runtime = client.app.state.tasks.manager.active_runtime
    with monkeypatch.context() as patch:
        patch.setattr(runtime.control, "stop", lambda: None)
        assert client.delete(url).status_code == 503
        assert client.get(url).json()["status"] == "running"
        assert runtime.handle.is_alive()
    assert client.delete(url).status_code == 204
    assert runtime.closed and not runtime.handle.is_alive()


@pytest.mark.usefixtures("simulated_executor")
def test_completion_and_stop_only_settle_once(client):
    url = create(client)
    client.post(url + "/start").raise_for_status()
    runtime = client.app.state.tasks.manager.active_runtime
    with ThreadPoolExecutor(2) as pool:
        stop = pool.submit(client.post, url + "/stop", json={"reason": "cancel"})
        pool.submit(runtime.control.finish).result()
        assert stop.result().status_code in {200, 409}
    task = client.get(url).json()
    assert task["status"] in {"stopped", "completed"}
    history = client.get(url + "/activity").json()
    assert len([item for item in history if not item["is_error"]
                and item["metadata"]["action"] in {"stop", "result"}]) == 1


def test_unapproved_rule_cannot_start(client):
    url = create(client, scope=[])
    response = client.post(url + "/targets/import", json={
        "targets": ["lab.example.org"], "source": "agent",
    })
    response.raise_for_status()
    assert client.post(url + "/start").status_code == 403
    assert client.post(url + "/control", json={"action": "start"}).status_code == 404
    assert client.post(URL + "/control/batch", json={}).status_code == 404
