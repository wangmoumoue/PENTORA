"""临时 PostgreSQL、真实任务与图服务。所有模型输入均为固定合成文档。"""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from pentora.agent.goals import GoalBatchDraft
from pentora.agent.goals.prompt import TEMPLATE as GOALS, user_message
from pentora.agent.planner import DocumentCatalog, PlanDraft, PlannerAgent
from pentora.agent.planner.models import Snapshot
from pentora.agent.planner.prompt import TEMPLATE, message
from pentora.agent.tests.test_goals import CASE, draft, encode, response
from pentora.agent.tests.test_goals_integration import create
from pentora.agent.tests.test_planner_contract import proposal
from pentora.engine import EngineConfig
from pentora.engine.tests.test_integration import settings, settled
from pentora.graphs.exploration.models import NodePatch
from pentora.llm import LLMRequest, Message, OpenAIProvider, ProviderConfig, TokenUsage
from pentora.llm.mock import MockLLMProvider, MockScript
from pentora.server.app import create_app
from pentora.server.engine import document_planner_factory
from pentora.tasks.lifecycle import Conflict


@contextmanager
def scenario(dsn, *, catalog=DocumentCatalog(), workers=2, transport=False, script=None, configure=None, worker_options=None):
    case = replace(CASE, goal="；".join(i.text for i in catalog.items))
    data = draft(*[(i.text, i.category) for i in catalog.items])
    providers, components, calls = [], [], []

    def build(profile, key, expected, reply):
        config = ProviderConfig("local", profile["id"] if profile else None)
        if transport:
            def send(req):
                assert b"json_schema" in req.content and b"docs.example.org" not in req.content
                return response(reply)
            p = OpenAIProvider(config, base_url=profile["base_url"], api_key="fake-private",
                               transport=httpx.MockTransport(send))
        else:
            s = MockScript(expected, error=reply) if isinstance(reply, str) else MockScript(
                expected, encode(reply), usage=TokenUsage(10, 5))
            p = MockLLMProvider(config, {key: s})
        providers.append(p)
        return p

    def goals(profile, key):
        expected = LLMRequest((Message("system", GOALS.body), Message("user", user_message(case, {}))),
                              output=GoalBatchDraft)
        return build(profile, key, expected, data)

    def planner(profile, key):
        index = len(components[-1].planner.planner.usage)
        calls.append(key)
        values, marker, reply = steps[index] if script is None else script[index]
        snap = Snapshot("", values, marker, 0, 0, "", 0, False, 0, 0)
        counts = {"root_domain": 1, "subdomain": 1} if worker_options and index else {}
        text = message(snap, catalog, counts, 65536)
        expected = LLMRequest((Message("system", TEMPLATE.body), Message("user", text)), output=PlanDraft)
        return build(profile, key, expected, reply)

    steps = [(("", "", ""), False, proposal("dispatch", "A1", "B1"))]
    values = ("title_present", catalog.result("B1"), "")
    if catalog.incomplete:
        steps.append((values, False, proposal("review")))
    else:
        if catalog.needs_marker:
            steps.append((values, False, proposal("wait")))
        steps.extend([(values, catalog.needs_marker, proposal("dispatch", "S1")),
                      (values[:2]+("table_complete",), catalog.needs_marker, proposal("finish"))])
    mode = "openai" if transport else "mock"
    factory = document_planner_factory(case, catalog, goals_source=mode, goals_provider=goals,
                                       planner_source=mode, planner_provider=planner, **(worker_options or {}))

    def capture(**runtime):
        agents = factory(**runtime)
        components.append(agents)
        if configure:
            configure(agents)
        return agents

    app = create_app(settings(dsn), engine_config=EngineConfig(workers), goals_factory=capture)
    with TestClient(app, base_url="http://localhost") as client:
        state = app.state
        profile = None
        if transport:
            with state.database.connect() as conn:
                profile = conn.execute("""INSERT INTO llm_profiles(name,format,model,base_url)
                    VALUES(%s,'openai','local','https://model.invalid/v1') RETURNING id""",
                                       (uuid4().hex,)).fetchone()["id"]
        yield state, create(client, case, llm_profile_id=profile), components, calls, providers


def plans(app, tid):
    return [r["metadata"] for r in app.exploration.list_activity(tid) if r["kind"] == "document_plan"]


def wait_for_wake(rt):
    async def ready():
        while not rt.waiting_for_wake:
            assert not rt.ending.is_set()
            await asyncio.sleep(0)
    asyncio.run_coroutine_threadsafe(ready(), rt.loop).result(4)


@pytest.mark.parametrize("mode", ["early", "marker", "missing", "transport"])
def test_p06_p07_rounds(database_dsn, mode, caplog):
    catalog = DocumentCatalog(needs_marker=mode == "marker", incomplete=mode == "missing")
    with scenario(database_dsn, catalog=catalog, transport=mode == "transport") as (app, tid, agents, calls, opened):
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        if catalog.needs_marker:
            wait_for_wake(rt)
            assert app.engine.notify(run)
            wait_for_wake(rt)
            assert len(calls) == 2
            app.tasks.control(tid, "pause")
            assert not app.engine.notify(run)
            app.tasks.control(tid, "resume")
            wait_for_wake(rt)
            agents[0].planner.planner.confirm_version()
            assert app.engine.notify(run)
        settled(app.tasks, tid, "failed" if catalog.incomplete else "completed")
        rows = plans(app, tid)
        assert [r["kind"] for r in rows] == (["dispatch", "review"] if catalog.incomplete else
            ["dispatch"] + (["wait"] if catalog.needs_marker else []) + ["dispatch", "finish"])
        assert len(set(calls)) == len(calls) == len(rows)
        nodes = app.exploration.list_nodes(tid)
        assert len([r for r in nodes if r["state"] == "open" and r["kind"] == "goal"]) == 3
        n = 2 if catalog.incomplete else 3
        assert len([r for r in nodes if r["state"] == "done"]) == n
        assert len([r for r in nodes if r["state"] == "confirmed"]) == n
        assert len(app.exploration.list_edges(tid)) == (7 if n == 2 else 11)
        assert not rt.thread.is_alive() and rt.loop.is_closed() and not app.engine.active_runtime
        summary = app.tasks.history(tid, 0, 20)[-1]["metadata"]["execution"]
        assert summary["completed"] == n and summary["planner_rounds"] == len(rows)
        assert all(r["usage"]["input_tokens"] == (12 if mode == "transport" else 10) for r in rows)
        if mode == "transport":
            assert all(p._client.is_closed() for p in opened)
            assert summary["source"] == "mixed" and "fake-private" not in caplog.text


def test_p01_control_rollback(database_dsn, monkeypatch):
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        audit = app.tasks.repo.audit

        def reject(conn, task, action, *args, **kwargs):
            audit(conn, task, action, *args, **kwargs)
            if action == "start":
                assert not app.engine.active_runtime.gate.is_set()
                raise OSError("lost")

        with monkeypatch.context() as patch:
            patch.setattr(app.tasks.repo, "audit", reject)
            with pytest.raises(OSError):
                app.tasks.control(tid, "start")
        assert not calls and not opened and not app.engine.active_runtime
        assert app.tasks.detail(tid)["status"] == "created"


@pytest.mark.parametrize("fault", ["insert_node", "add_edge", "log_activity", "save_progress"])
def test_p09_atomic(database_dsn, monkeypatch, fault):
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        store = app.exploration.store
        original = getattr(store, fault)
        hits = []

        def fail(*args, **kwargs):
            result = original(*args, **kwargs)
            if calls:
                hits.append(1)
                if len(hits) == (1 if fault == "save_progress" else 2):
                    raise OSError("injected")
            return result

        monkeypatch.setattr(store, fault, fail)
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert hits and not plans(app, tid) and len(calls) == 1
        assert len(app.exploration.list_nodes(tid)) == 4
        assert len(app.exploration.list_edges(tid)) == 3
        with app.database.connect() as conn:
            assert not conn.execute("SELECT 1 FROM planner_progress WHERE exploration_id=%s",
                                    (agents[0].goals.exploration_id,)).fetchone()


@pytest.mark.parametrize("fault", ["lost", "unreadable", "conflict"])
def test_p10_confirmation(database_dsn, monkeypatch, fault):
    original, verify = PlannerAgent._commit, PlannerAgent._verify

    def lost(self, cancelled, meta, keys):
        original(self, cancelled, meta, keys)
        raise OSError("ack")

    def check(self, cancelled, meta, keys):
        if fault == "unreadable":
            raise OSError
        if fault == "conflict":
            meta = dict(meta, decision_id="foreign")
        return verify(self, cancelled, meta, keys)

    monkeypatch.setattr(PlannerAgent, "_commit", lost)
    monkeypatch.setattr(PlannerAgent, "_verify", check)
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "completed" if fault == "lost" else "failed")
        rows = plans(app, tid)
        assert len(rows) == len(calls) == (3 if fault == "lost" else 1)
        assert len(set(i for row in rows for i in row["ids"])) == (3 if fault == "lost" else 2)
        if fault != "lost":
            assert not any(n["state"] == "done" for n in app.exploration.list_nodes(tid))


@pytest.mark.parametrize("fault", ["retry", "refused", "wait", "invalid", "capacity"])
def test_p05_p16_bounds(database_dsn, monkeypatch, fault):
    from pentora.agent.core import ContextPolicy

    monkeypatch.setattr(PlannerAgent, "retry_delays", (0.001, 0.001))
    monkeypatch.setattr(PlannerAgent, "wait_seconds", 0.001)

    def configure(agents):
        if fault == "capacity":
            agents.planner.planner.policy = ContextPolicy(max_input_bytes=32)

    script = [(("", "", ""), False, {"retry": "transport", "refused": "refused",
                                      "invalid": proposal("finish")}.get(fault, proposal("review")))]*3
    with scenario(database_dsn, catalog=DocumentCatalog(needs_marker=True), configure=configure,
                  script=None if fault == "wait" else script) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        rows = plans(app, tid)
        assert rows[-1]["state"] == "needs_attention"
        assert len(calls) == {"retry": 3, "wait": 2}.get(fault, 1)
        assert [r["kind"] for r in rows] == {
            "retry": ["retry", "retry", "review"],
            "wait": ["dispatch"]+["wait"]*4+["review"],
        }.get(fault, ["review"])


@pytest.mark.parametrize("workers", [1, 2, 8])
def test_p08_p19_barrier(database_dsn, workers):
    from concurrent.futures import Future
    from pentora.engine.tests.mocks.main import MockMainAgent, MockQuery

    entered, second, release, seen = Event(), Event(), Future(), []

    def configure(agents):
        check = agents.worker.check

        async def gated(work_id):
            seen.append(work_id)
            if len(seen) == 1:
                entered.set()
                await asyncio.wrap_future(release)
                return await check(work_id)
            result = await check(work_id)
            second.set()
            return result
        agents.worker.check = gated

    with scenario(database_dsn, workers=workers, configure=configure) as (app, tid, agents, calls, opened):
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        try:
            assert entered.wait(3)
            if workers > 1:
                assert second.wait(3)
            assert len(seen) == min(2, workers) and len(calls) == 1
            assert not app.engine.notify(run+1) and not app.engine.notify(run)

            async def read():
                main = MockMainAgent(app.tasks, app.exploration, app.assets, app.findings, allowed_tasks=[tid])
                try:
                    ticket = main.submit(MockQuery(task_id=tid, request_id="read"))
                    assert (await main.wait(ticket, 3))["data"]["exploration_id"] == agents[0].goals.exploration_id
                finally:
                    await main.close(3)
            asyncio.run(read())
            assert rt.thread.is_alive() and len(calls) == 1
        finally:
            release.set_result(None)
        settled(app.tasks, tid, "completed")
        assert len(seen) == len(set(seen)) == 3 and len(calls) == 3


@pytest.mark.parametrize("fault", ["error", "wrong_id"])
def test_p15_worker_failure(database_dsn, fault):
    from pentora.engine import CheckResult

    def configure(agents):
        first = asyncio.Event()
        check = agents.worker.check
        seen = []

        async def fail(work_id):
            seen.append(work_id)
            if len(seen) == 1:
                result = await check(work_id)
                first.set()
                return result
            await first.wait()
            if fault == "error":
                raise RuntimeError("worker failed")
            return CheckResult(work_id+100, 1)
        agents.worker.check = fail
    with scenario(database_dsn, configure=configure) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert len(calls) == 1 and [r["kind"] for r in plans(app, tid)] == ["dispatch"]
        assert sum(n["state"] == "done" for n in app.exploration.list_nodes(tid)) == 1


@pytest.mark.parametrize("fault", ["edit", "revoke", "stop", "timeout", "paused_ack", "cancel_ack"])
def test_p02_p11_p13_p14(database_dsn, fault, monkeypatch):
    from concurrent.futures import Future, ThreadPoolExecutor
    from pentora.graphs.exploration.models import GoalWrite
    entered, release = Event(), Future()
    request, commit = PlannerAgent._request, PlannerAgent._commit

    async def held(self, *args):
        if not fault.endswith("_ack"):
            entered.set()
            await asyncio.wrap_future(release)
        return await request(self, *args)

    def after_commit(self, cancelled, meta, keys):
        commit(self, cancelled, meta, keys)
        if fault.endswith("_ack") and meta["round"] == 1:
            entered.set()
            if fault == "cancel_ack":
                assert cancelled.wait(3)
            else:
                release.result(4)

    monkeypatch.setattr(PlannerAgent, "_request", held)
    monkeypatch.setattr(PlannerAgent, "_commit", after_commit)
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        assert entered.wait(3)
        if fault == "edit":
            app.exploration.edit_goal(tid, agents[0].goals.references[0].node_id, GoalWrite(text="变更"))
            release.set_result(None)
        elif fault == "revoke":
            with app.database.connect() as conn:
                conn.execute("UPDATE task_scope SET approved_by_operator=false WHERE task_id=%s", (tid,))
            release.set_result(None)
        elif fault == "paused_ack":
            with ThreadPoolExecutor() as pool:
                pending = pool.submit(app.tasks.control, tid, "pause")
                assert rt.pause_requested.wait(3)
                release.set_result(None)
                assert pending.result(3).status == "paused"
            assert not rt.completed and len(plans(app, tid)) == 1
            app.tasks.control(tid, "resume")
        elif fault == "timeout":
            app.engine.activate(run, 0)
        else:
            app.tasks.control(tid, "stop", "取消核对")
        settled(app.tasks, tid, {"edit": "failed", "timeout": "timeout", "paused_ack": "completed"}.get(
            fault, "stopped"))
        assert len(plans(app, tid)) == {"paused_ack": 3, "cancel_ack": 1}.get(fault, 0)
        assert rt.completed == (3 if fault == "paused_ack" else 0)
        assert not rt.thread.is_alive() and rt.loop.is_closed()


def test_p03_p12_p18_protected(database_dsn):
    from pentora.graphs.asset.models import AssetWrite
    from pentora.graphs.exploration.models import ActivityWrite, EdgeWrite
    with scenario(database_dsn, catalog=DocumentCatalog(needs_marker=True)) as (app, tid, agents, calls, opened):
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        wait_for_wake(rt)
        graph = app.exploration
        node = plans(app, tid)[0]["ids"][0]
        goal = agents[0].goals.references[0].node_id
        with pytest.raises(Conflict):
            graph.update_node(tid, node, NodePatch(payload={"forged": True}))
        with pytest.raises(Conflict):
            graph.delete_edge(tid, goal, node, "spawns")
        with pytest.raises(Conflict):
            graph.add_edge(tid, EdgeWrite(src_id=node, dst_id=goal, rel="proves"))
        graph.record_activity(tid, ActivityWrite(summary="document_marker"))
        scope = app.tasks.detail(tid)["scope"]
        app.assets.ingest(AssetWrite(type="subdomain", domain="other.example.org"), task_id=tid)
        assert app.tasks.detail(tid)["scope"] == scope
        assert app.engine._call(rt, lambda: (rt.wake(), rt.wake(), rt.event_queue.qsize())) == (True, True, 1)
        wait_for_wake(rt)
        assert len(calls) == 2 and not app.engine.notify(run+1)
        app.tasks.control(tid, "stop", "结束")
        settled(app.tasks, tid, "stopped")
        with pytest.raises(Conflict):
            agents[0].planner.planner.confirm_version()


def test_p16_stall(database_dsn, monkeypatch):
    monkeypatch.setattr(PlannerAgent, "retry_delays", (0.001, 0.002))
    script = [(("", "", ""), False, proposal("dispatch"))]*2
    with scenario(database_dsn, script=script) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert [r["state"] for r in plans(app, tid)] == ["stalled", "needs_attention"]
        assert len(calls) == 2


@pytest.mark.parametrize("fault", ["stop", "timeout", "shutdown"])
def test_p17_final_race(database_dsn, fault, monkeypatch):
    entered = Event()
    verify = PlannerAgent._verify

    def final(self, cancelled, meta, keys):
        result = verify(self, cancelled, meta, keys)
        if meta["kind"] == "finish":
            entered.set()
            assert cancelled.wait(3)
        return result
    monkeypatch.setattr(PlannerAgent, "_verify", final)
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        run = app.tasks.control(tid, "start").run_id
        assert entered.wait(4)
        if fault == "stop":
            app.tasks.control(tid, "stop", "停止")
        elif fault == "timeout":
            app.engine.activate(run, 0)
        else:
            app.tasks.close()
        settled(app.tasks, tid, dict(stop="stopped", timeout="timeout", shutdown="interrupted")[fault])
        assert plans(app, tid)[-1]["kind"] == "finish"
        assert len(app.tasks.history(tid, 0, 20)) == 3
        assert app.engine.active_runtime is None


def test_p19_reuse(database_dsn):
    from pentora.tasks.models import TaskCreateRequest
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        first = app.tasks.control(tid, "start").run_id
        settled(app.tasks, tid, "completed")
        case = agents[0].goals.case
        second = app.tasks.create(TaskCreateRequest(
            goal=case.goal, description=case.description,
            scope=[dict(kind=k, value=v) for _, k, v in case.scopes],
            constraints=[dict(kind=k, text=v) for k, v in case.constraints]))
        new_id = second.id
        assert app.tasks.control(new_id, "start").run_id != first
        assert not app.engine.notify(first)
        settled(app.tasks, new_id, "completed")
        assert len(set(calls)) == 6
        assert agents[0].planner.planner is not agents[1].planner.planner
        assert {n["id"] for n in app.exploration.list_nodes(tid)}.isdisjoint(
            n["id"] for n in app.exploration.list_nodes(new_id))


def test_p05_p14_cancel_provider(database_dsn, monkeypatch):
    entered, cleaned = Event(), Event()
    original = MockLLMProvider._send

    async def hold(self, key, request, schema):
        if request.output is not PlanDraft:
            return await original(self, key, request, schema)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
    monkeypatch.setattr(MockLLMProvider, "_send", hold)
    with scenario(database_dsn) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        assert entered.wait(3)
        app.tasks.control(tid, "stop", "停止")
        settled(app.tasks, tid, "stopped")
        assert cleaned.is_set() and not plans(app, tid)
        assert all(p._closing and not p._calls for p in opened)


def test_p07_reordered_feedback(database_dsn):
    # 先计数、后核对，三次独立派发，汇总仍按原清单关联前置事实。
    script = [(("", "", ""), False, proposal("dispatch", "B1")),
              (("", "chapters_3", ""), False, proposal("dispatch", "A1")),
              (("title_present", "chapters_3", ""), False, proposal("dispatch", "S1")),
              (("title_present", "chapters_3", "table_complete"), False, proposal("finish"))]
    with scenario(database_dsn, script=script) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "completed")
        nodes = app.exploration.list_nodes(tid)
        intents = [n["payload"] for n in nodes if n["kind"] == "intent"]
        facts = {n["payload"]["key"]: n["id"] for n in nodes if n["state"] == "confirmed"}
        assert [i["key"] for i in intents] == ["B1", "A1", "S1"]
        assert intents[-1]["parents"] == [facts["A1"], facts["B1"]]
        assert len(calls) == 4


def test_p10_duplicate_batch(database_dsn):
    from pentora.engine import PlanDecision

    def configure(agents):
        plan = agents.planner.plan
        first = []

        async def duplicate(event, goals):
            if first:
                return PlanDecision("dispatch", event.run_id, 2, first[0].receipt_id+1, first[0].work_ids)
            result = await plan(event, goals)
            first.append(result)
            return result
        agents.planner.plan = duplicate

    with scenario(database_dsn, configure=configure) as (app, tid, agents, calls, opened):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert len(calls) == 1
        assert sum(n["state"] == "done" for n in app.exploration.list_nodes(tid)) == 2
