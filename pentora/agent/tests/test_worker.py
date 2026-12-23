"""仅使用本地合成数据、模拟传输和临时 PostgreSQL。"""

import asyncio
import json
from threading import Event

import httpx
import pytest

from pentora.agent.core.document_views import Directory, Selection, View, project
from pentora.agent.planner import DocumentCatalog
from pentora.agent.tests.test_goals import encode, response
from pentora.agent.tests.test_planner import scenario, settled
from pentora.agent.worker import WorkerAgent
from pentora.agent.worker import documents as doc
from pentora.llm import LLMRequest, Message, OpenAIProvider, ProviderConfig
from pentora.llm.mock import MockLLMProvider, MockScript


def options(catalog, opened, *, transport=False, directory=Directory(), wrong=False, trim=False):
    def build(profile, key):
        item = key.split(".")[0]
        config = ProviderConfig("local", profile["id"] if profile else None)
        spec = next(i for i in catalog.items if i.key == item)
        visible = directory.visible(doc.view_types(item))
        # 测试脚本选择不同视图，B 的第二页只有在第一轮结果回填后才可见。
        name = next(v.name for v in visible if v.shape == ("size" if item == "A1" else "pages"))
        pages = [1, 2] if item == "B1" and not catalog.incomplete else [1]
        replies = [dict(selection=dict(view=name, page=p), answer=None) for p in pages]
        replies.append(dict(selection=None, answer="missing" if wrong else catalog.result(item)))
        if transport:
            def send(req):
                messages = json.loads(req.content)["messages"]
                assert messages[0]["content"] == doc.TEMPLATE.body
                data = json.loads(messages[-1]["content"])
                index = len(data["observations"])
                assert data["requirement"] == spec.text and len(messages) == (2 if trim else 2+2*index)
                if item == "B1" and index == 1 and not catalog.incomplete:
                    assert data["observations"][0]["more"]
                return response(replies[index])
            provider = OpenAIProvider(config, base_url=profile["base_url"], api_key="fake-private",
                                      transport=httpx.MockTransport(send))
        else:
            scripts, history, observations = {}, [Message("system", doc.TEMPLATE.body)], []
            rows = doc.material(catalog, item, {k: {"payload": {"result": catalog.result(k)}}
                                               for k in spec.requires})
            for i, reply in enumerate(replies):
                history.append(Message("user", doc.message(spec, visible, observations)))
                scripts[f"{key}.{i}"] = MockScript(LLMRequest(tuple(history), output=doc.Draft), encode(reply))
                history.append(Message("assistant", encode(reply)))
                if reply["selection"]:
                    observations.append(project(visible, rows, Selection(**reply["selection"]), observations))
            provider = MockLLMProvider(config, scripts)
        opened.append(provider)
        return provider
    return dict(worker_provider=build, worker_source="openai" if transport else "mock", document_views=directory)


def receipts(app, tid):
    return [a["metadata"]["receipt"] for a in app.exploration.list_activity(tid)
            if a["kind"] == "document_result"]


@pytest.mark.parametrize("transport,missing", [(False, False), (True, False), (False, True)])
def test_document_delivery(database_dsn, transport, missing, caplog):
    catalog = DocumentCatalog(version="document-v2", incomplete=missing)
    opened = []
    config = options(catalog, opened, transport=transport, directory=Directory((View("n", "size"), View("p", "pages"))))
    with scenario(database_dsn, catalog=catalog, transport=transport, worker_options=config) as (app, tid, agents, *_):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed" if missing else "completed")
        rows = receipts(app, tid)
        assert len({r["conversation"] for r in rows}) == len(opened) == (2 if missing else 3)
        assert {r["data_source"] for r in rows} == {"mock"}
        assert len({r["asset"] for r in rows}) == 1
        assert sum(r["candidate"] is not None for r in rows) == int(missing)
        assert {o["view"] for r in rows for o in r["audit"]} == {"n", "p"}
        assert sum(len(r["audit"]) for r in rows) == (2 if missing else 4)
        if transport:
            assert all(p._client.is_closed() for p in opened)
            assert sum(r["usage"]["input"]["known_sum"] for r in rows) == 7*12
            assert "fake-private" not in caplog.text
        with app.database.connect() as conn:
            assert conn.execute("SELECT count(*) n FROM findings WHERE task_id=%s AND status='unconfirmed' "
                                "AND verification_status='unverified'", (tid,)).fetchone()["n"] == int(missing)
            assert conn.execute("SELECT count(*) n FROM exploration_anchors x JOIN exploration_nodes n "
                                "ON n.id=x.node_id WHERE n.exploration_id=%s AND n.kind='fact'",
                                (agents[0].goals.exploration_id,)).fetchone()["n"] == len(rows)


@pytest.mark.parametrize("workers,action", [(1, "resume"), (2, "resume"), (2, "rollback"), (2, "stop")])
def test_park(database_dsn, monkeypatch, workers, action):
    from concurrent.futures import Future
    from pentora.agent.core import AgentSession
    from pentora.engine.runtime import EngineRuntime

    catalog = DocumentCatalog(version="document-v2")
    opened, sessions, seen = [], {}, []
    ready, release = Event(), Future()
    run_turn, pause = AgentSession.run_turn, EngineRuntime.pause

    async def observe(self, turn):
        result = await run_turn(self, turn)
        if self.scope.role == "worker":
            wid = self.scope.work_id
            assert sessions.setdefault(wid, self) is self
            seen.append((wid, turn.context.request_id))
            if not release.done():
                if len(sessions) == workers:
                    ready.set()
                await asyncio.wrap_future(release)
        return result

    def request(rt):
        pause(rt)
        if not release.done():
            release.set_result(None)

    monkeypatch.setattr(AgentSession, "run_turn", observe)
    monkeypatch.setattr(EngineRuntime, "pause", request)
    with scenario(database_dsn, catalog=catalog, workers=workers,
                  worker_options=options(catalog, opened)) as (app, tid, agents, calls, _):
        app.tasks.control(tid, "start")
        rt = app.engine.active_runtime
        try:
            assert ready.wait(4)
            assert len(rt.active_work) == len(sessions) == len(opened) == workers
            assert len(set(sessions.values())) == workers
            app.tasks.control(tid, "pause")
            assert rt.paused.is_set() and all(w.parked for w in rt.active_work.values())
            assert not receipts(app, tid) and len(calls) == 1
            if action == "rollback":
                audit = app.tasks.repo.audit

                def reject(conn, task, op, *args, **kwargs):
                    audit(conn, task, op, *args, **kwargs)
                    if op == "resume":
                        raise OSError("rollback")

                with monkeypatch.context() as patch:
                    patch.setattr(app.tasks.repo, "audit", reject)
                    with pytest.raises(OSError):
                        app.tasks.control(tid, "resume")
                assert app.tasks.detail(tid)["status"] == "paused" and not rt.gate.is_set()
                assert len(seen) == workers and not receipts(app, tid)
            if action == "stop":
                app.tasks.control(tid, "stop", "合成测试结束")
                assert app.tasks.detail(tid)["status"] == "stopped" and not receipts(app, tid)
            else:
                app.tasks.control(tid, "resume")
                settled(app.tasks, tid, "completed")
                assert len(seen) == len(set(seen)) == 7
                assert len(receipts(app, tid)) == len(opened) == 3
            assert not rt.active_work and rt.loop.is_closed()
            assert all(s._state == "closed" for s in sessions.values())
        finally:
            if not release.done():
                release.set_result(None)


@pytest.mark.parametrize("fault", ["lost", "rollback", "unreadable", "wrong", "duplicate", "tamper"])
def test_transaction(database_dsn, monkeypatch, fault):
    catalog = DocumentCatalog(version="document-v2")
    opened = []
    original = WorkerAgent._transaction

    def inject(self, cancelled, wid, ctx=None, delivery=None):
        if fault == "unreadable" and ctx and not delivery:
            raise OSError("read unavailable")
        result = original(self, cancelled, wid, ctx, delivery)
        if delivery and fault == "lost":
            raise OSError("ack unavailable")
        if delivery and fault == "duplicate":
            assert original(self, cancelled, wid, ctx, delivery)["conversation"] == ctx.conversation
        return result

    monkeypatch.setattr(WorkerAgent, "_transaction", inject)
    with scenario(database_dsn, catalog=catalog, workers=1,
                  worker_options=options(catalog, opened, wrong=fault == "wrong")) as (app, tid, *_):
        store = app.exploration.store
        log = store.log_activity

        def activity(conn, exp, kind, *args, **kwargs):
            if kind == "document_result" and fault == "tamper":
                kwargs["metadata"]["receipt"]["input"] = "wrong"
            row = log(conn, exp, kind, *args, **kwargs)
            if kind == "document_result" and fault == "rollback":
                raise OSError("rollback")
            return row

        monkeypatch.setattr(store, "log_activity", activity)
        app.tasks.control(tid, "start")
        success = fault in ("lost", "duplicate")
        settled(app.tasks, tid, "completed" if success else "failed")
        assert len(opened) == (3 if success else 1)
        assert len(receipts(app, tid)) == (3 if success else int(fault in ("tamper", "unreadable")))
        if fault in ("rollback", "wrong"):
            assert not app.assets.counts(tid)
            assert not any(n["state"] == "done" for n in app.exploration.list_nodes(tid))


def test_bounded_views():
    from pydantic import ValidationError
    views = Directory().visible(("pages",))
    sel = Selection(view="slice", page=1)
    assert project(views, (), sel, []).status == "empty"
    assert project(views, None, sel, []).status == "missing"
    with pytest.raises(ValidationError):
        Selection(view="slice", page=True)
    with pytest.raises(ValueError):
        Directory((View("a", "size"), View("a", "pages")))
    for invalid in (Selection(view="total", page=1), Selection(view="slice", page=2), sel):
        with pytest.raises(ValueError):
            project(views, (), invalid, [project(views, (), sel, [])])


def test_candidate_rollback(database_dsn, monkeypatch):
    from pentora.findings.service import FindingService
    catalog = DocumentCatalog(version="document-v2", incomplete=True)
    original = FindingService.create
    inserted = []

    def rollback(self, *args, **kwargs):
        inserted.append(original(self, *args, **kwargs)["id"])
        raise OSError("after candidate")

    monkeypatch.setattr(FindingService, "create", rollback)
    with scenario(database_dsn, catalog=catalog, workers=1,
                  worker_options=options(catalog, [])) as (app, tid, *_):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert len(inserted) == 1
        assert [r["answer"] for r in receipts(app, tid)] == ["title_present"]
        assert not any(n["kind"] == "finding" for n in app.exploration.list_nodes(tid))
        with app.database.connect() as conn:
            assert not conn.execute("SELECT id FROM findings WHERE task_id=%s", (tid,)).fetchall()


@pytest.mark.parametrize("fault", ["pause_timeout", "stop", "timeout", "duplicate", "no_basis"])
def test_inflight(database_dsn, monkeypatch, fault):
    from concurrent.futures import Future
    from pentora.llm import LLMError
    from pentora.tasks.lifecycle import ExecutionError
    catalog = DocumentCatalog(version="document-v2")
    entered, exited, release = Event(), Event(), Future()
    send = MockLLMProvider._send

    async def block(self, key, request, schema):
        if request.output is not doc.Draft:
            return await send(self, key, request, schema)
        if fault == "timeout":
            raise LLMError("timeout", "request")
        if fault == "duplicate" and key.endswith(".1"):
            first = key[:-1]+"0"
            return await send(self, first, self._scripts[first].expected, schema)
        if fault == "no_basis":
            last = key[:-1]+"1"
            return await send(self, last, self._scripts[last].expected, schema)
        if fault in ("stop", "pause_timeout") and not entered.is_set():
            entered.set()
            try:
                await asyncio.wrap_future(release)
            finally:
                exited.set()
        return await send(self, key, request, schema)

    monkeypatch.setattr(MockLLMProvider, "_send", block)
    with scenario(database_dsn, catalog=catalog, workers=1,
                  worker_options=options(catalog, [])) as (app, tid, *_):
        app.tasks.control(tid, "start")
        rt = app.engine.active_runtime
        if fault in ("stop", "pause_timeout"):
            try:
                assert entered.wait(4)
                if fault == "stop":
                    app.tasks.control(tid, "stop", "取消等待")
                    assert exited.is_set() and not rt.thread.is_alive() and not receipts(app, tid)
                    return
                with pytest.raises((ExecutionError, TimeoutError)):
                    app.tasks.control(tid, "pause")
                assert not rt.paused.is_set() and not receipts(app, tid)
            finally:
                if not release.done():
                    release.set_result(None)
        settled(app.tasks, tid, "completed" if fault == "pause_timeout" else "failed")
        assert len(receipts(app, tid)) == (3 if fault == "pause_timeout" else 0)


def test_observation_integrity():
    from pentora.tasks.lifecycle import Conflict
    from pentora.agent.planner.agent import digest
    with pytest.raises(Conflict):
        doc.validate_observations("B1", ("甲", "乙", "丙"), {"audit": [
            dict(id="O1", view="p", shape="pages", page=1, status="ok",
                 value=digest([["甲", "乙"], None]), more=True)]})
    with pytest.raises(Conflict):
        doc.validate_observations("A1", ("甲",), {"audit": [
            dict(id="O1", view="p", shape="pages", page=1, status="ok",
                 value=digest([["乙"], None]), more=False)]})


def test_reuse(database_dsn):
    from pentora.tasks.models import TaskCreateRequest
    catalog = DocumentCatalog(version="document-v2")
    with scenario(database_dsn, catalog=catalog, worker_options=options(catalog, [])) as (app, tid, agents, *_):
        first = app.tasks.control(tid, "start").run_id
        settled(app.tasks, tid, "completed")
        case = agents[0].goals.case
        new = app.tasks.create(TaskCreateRequest(goal=case.goal, description=case.description,
            scope=[dict(kind=k, value=v) for _, k, v in case.scopes],
            constraints=[dict(kind=k, text=v) for k, v in case.constraints]))
        assert app.tasks.control(new.id, "start").run_id != first
        assert not app.engine.notify(first)
        settled(app.tasks, new.id, "completed")
        assert agents[0].worker is not agents[1].worker
        for key in ("conversation", "input"):
            assert len({r[key] for t in (tid, new.id) for r in receipts(app, t)}) == 6


@pytest.mark.parametrize("bad", [True, -1, 0, "1", 1.5])
def test_invalid_id(bad):
    from pentora.tasks.lifecycle import Conflict
    with pytest.raises(Conflict):
        asyncio.run(WorkerAgent.check_with_control(None, bad, None))


def test_context_trim(database_dsn, monkeypatch):
    from pentora.agent.core import AgentSession, ContextPolicy
    from pentora.agent.core import session as module
    original, context = AgentSession.run_turn, module.build_context
    seen = []

    def limited(scope, records, system, current, policy):
        if scope.role != "worker":
            return context(scope, records, system, current, policy)
        budget = len(system.content.encode()) + len(current.content.encode())
        result = context(scope, records, system, current, ContextPolicy(keep_recent_turns=0, max_input_bytes=budget))
        assert len(result.messages) == 2
        assert len(json.loads(current.content)["observations"]) == len(records)
        return result

    async def observe(self, turn):
        result = await original(self, turn)
        if self.scope.role == "worker":
            seen.append(len(self.history()))
        return result

    monkeypatch.setattr(module, "build_context", limited)
    monkeypatch.setattr(AgentSession, "run_turn", observe)
    catalog = DocumentCatalog(version="document-v2")
    config = options(catalog, [], transport=True, trim=True)
    with scenario(database_dsn, catalog=catalog, transport=True, worker_options=config) as (app, tid, *_):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "completed")
        assert sorted(seen) == [2, 2, 2, 4, 4, 4, 6]


def test_competing_delivery(database_dsn, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Barrier
    from pentora.tasks.lifecycle import Conflict
    original = WorkerAgent._transaction
    outcomes = []

    def submit(self, cancelled, work_id, ctx=None, delivery=None):
        if delivery is None or ctx.key != "A1":
            return original(self, cancelled, work_id, ctx, delivery)
        gate = Barrier(2, timeout=3)

        def compete(other):
            gate.wait()
            try:
                original(self, cancelled, work_id, other, delivery)
                outcomes.append(other.conversation)
            except Conflict:
                outcomes.append("conflict")

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(compete, (ctx, replace(ctx, conversation="competing"))))
        if ctx.conversation not in outcomes:
            raise Conflict("competing delivery")

    monkeypatch.setattr(WorkerAgent, "_transaction", submit)
    catalog = DocumentCatalog(version="document-v2")
    with scenario(database_dsn, workers=1, catalog=catalog, worker_options=options(catalog, [])) as (app, tid, *_):
        app.tasks.control(tid, "start")
        app.tasks.manager._observer.join(4)
        assert outcomes.count("conflict") == 1 and len(outcomes) == 2
        winner, = [x for x in outcomes if x != "conflict"]
        settled(app.tasks, tid, "failed" if winner == "competing" else "completed")
        assert [r["conversation"] for r in receipts(app, tid) if r["answer"] == "title_present"] == [winner]


@pytest.mark.parametrize("when", ["before_commit", "after_commit"])
def test_cancel_write(database_dsn, monkeypatch, when):
    from concurrent.futures import ThreadPoolExecutor
    catalog = DocumentCatalog(version="document-v2")
    entered, release, cancelled = Event(), Event(), Event()
    original = WorkerAgent._transaction

    def delayed(self, signal, work_id, ctx=None, delivery=None):
        if not delivery:
            return original(self, signal, work_id, ctx, delivery)
        if when == "after_commit":
            original(self, signal, work_id, ctx, delivery)
        entered.set()
        if signal.wait(3):
            cancelled.set()
        assert release.wait(3)
        if when == "before_commit":
            return original(self, signal, work_id, ctx, delivery)

    monkeypatch.setattr(WorkerAgent, "_transaction", delayed)
    with scenario(database_dsn, workers=1, catalog=catalog, worker_options=options(catalog, [])) as (app, tid, *_):
        app.tasks.control(tid, "start")
        rt = app.engine.active_runtime
        assert entered.wait(4)
        with ThreadPoolExecutor(max_workers=1) as pool:
            stop = pool.submit(app.tasks.control, tid, "stop", "合成取消")
            try:
                assert cancelled.wait(3) and rt.thread.is_alive() and rt.active_work
                assert app.engine.active_runtime is rt
            finally:
                release.set()
            stop.result(4)
        assert not rt.thread.is_alive() and not rt.active_work
        assert app.tasks.detail(tid)["status"] == "stopped"
        assert len(receipts(app, tid)) == int(when == "after_commit")
        assert rt.completed == 0
