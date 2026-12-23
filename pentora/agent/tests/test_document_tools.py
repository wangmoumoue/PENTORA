"""只读合成文档目录、反馈、预算和回执回归。无网络请求。"""

import asyncio
from dataclasses import replace
import json

import httpx
import pytest
from pydantic import ValidationError

from pentora.agent.core import document_views as views
from pentora.agent.core.document_views import (
    Directory, DocumentTools, Limits, Listing, Selection, Statistics, View, parse_choice,
)
from pentora.agent.planner import DocumentCatalog
from pentora.agent.tests.test_goals import response
from pentora.agent.tests.test_planner import scenario, settled
from pentora.agent.tests.test_session import scenario as offline
from pentora.agent.tests.test_worker import options, receipts
from pentora.agent.worker import documents as doc
from pentora.engine.runtime import WorkExecution
from pentora.llm import OpenAIProvider, ProviderConfig
from pentora.tasks.lifecycle import Conflict


def custom(limits=Limits()):
    return Directory((View("lines", "list"),), limits).register(View("number", "stats"))


def test_registry():
    original = Directory((View("lines", "list"),))
    new = original.register(View("number", "stats"))
    assert original.lookup("number", ("stats",)) is None
    assert new.lookup("number", ("list",)) is None
    assert new.lookup("number", ("stats",)).declaration()["parameters"]["measure"]["enum"] == ["rows", "nonblank"]
    with pytest.raises(ValueError):
        new.register(View("lines", "pages"))
    with pytest.raises(ValueError):
        new.register(lambda: None)
    with pytest.raises(ValueError):
        View("x", "unknown")


@pytest.mark.parametrize("raw", [
    dict(view="lines", reverse=1), dict(view="number", measure="size"),
    dict(view="number", measure="rows", other=123), dict(view="slice", page=False),
    dict(view="lines", reverse=False, page=1),
])
def test_strict_arguments(raw):
    with pytest.raises(ValidationError):
        parse_choice(raw)


@offline
async def test_binding_and_isolation():
    table = Directory()
    a = DocumentTools(1, table, ("pages", "stats"), ("", "乙", "丙"))
    b = DocumentTools(2, table, ("pages",), ("甲",))
    first = Selection(view="slice", page=1)
    selected = Statistics(view="statistics", measure="nonblank")
    row = await a.read(1, first, ())
    assert row.values == ("", "乙") and row.more
    assert (await a.read(1, selected, (row,))).count == 2
    with pytest.raises(PermissionError):
        await b.read(1, first, ())
    with pytest.raises(PermissionError):
        await b.read(2, selected, ())
    with pytest.raises(PermissionError):
        await b.read(2, Selection(view="slice", page=2), (row,))
    with pytest.raises(PermissionError):
        await a.read(1, Selection(view="unknown", page=1), ())
    assert (await b.read(2, first, ())).values == ("甲",)


@offline
@pytest.mark.parametrize("failure", ["timeout", "oversize", "failed", "invalid_result", "cancel"])
async def test_typed_failure(monkeypatch, failure):
    entered, ended = asyncio.Event(), asyncio.Event()
    directory = custom(Limits(tool_seconds=0.02 if failure == "timeout" else 2,
                              result_bytes=8 if failure == "oversize" else 1024))
    tools = DocumentTools(12, directory, ("list",), ("样本甲",))
    real = views._read

    async def injected(*args):
        entered.set()
        try:
            if failure in ("timeout", "cancel"):
                await asyncio.Event().wait()
            if failure == "failed":
                raise OSError("private synthetic text")
            result = await real(*args)
            return replace(result, call_id="foreign") if failure == "invalid_result" else result
        finally:
            ended.set()

    monkeypatch.setattr(views, "_read", injected)
    job = asyncio.create_task(tools.read(12, Listing(view="lines", reverse=False), ()))
    await asyncio.wait_for(entered.wait(), 2)
    if failure == "cancel":
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    else:
        row = await job
        assert row.status == failure and row.values == () and row.count is None
        assert row.work_id == 12 and row.call_id != "foreign"
        assert "private" not in str(row)
    assert ended.is_set()


def scripts(directory, seen, mode):
    # 专用传输夹具，按收到的反馈生成测试回复。不能作为模型推理证据。
    def factory(profile, key):
        item = key.split(".")[0]

        def send(request):
            data = json.loads(json.loads(request.content)["messages"][-1]["content"])
            names = {v["view"] for v in data["views"]}
            assert names == ({"lines"} if item == "S1" else {"number", "lines"})
            history = data["observations"]
            seen.append((item, history))
            if not history or mode == "stalled":
                choice = dict(view="lines", page=1) if item == "A1" else dict(view="lines", reverse=False)
                if item == "B1":
                    choice = dict(view="number", measure="rows")
                return response(dict(selection=choice, answer=None))
            if history[-1]["status"] == "invalid_arguments":
                assert history[-1]["ref"] == "O1"
                return response(dict(selection=dict(view="lines", reverse=True), answer=None))
            if item == "B1":
                answer = "chapters_" + str(history[-1]["count"])
            else:
                answer = "title_present" if item == "A1" else "table_complete"
            return response(dict(selection=None, answer=answer))

        return OpenAIProvider(ProviderConfig("local", profile["id"]), base_url=profile["base_url"],
                              api_key="fake-private", transport=httpx.MockTransport(send))
    return dict(worker_provider=factory, worker_source="openai", document_views=directory)


@pytest.mark.parametrize("mode", ["colours", "empty", "stalled", "rounds", "calls"])
def test_feedback(database_dsn, mode):
    seen = []
    limits = Limits(turns=2 if mode == "rounds" else 5, calls=1 if mode == "calls" else 4)
    catalog = DocumentCatalog(version="document-v2", edition="empty" if mode == "empty" else "colours")
    with scenario(database_dsn, workers=1, transport=True, catalog=catalog,
                  worker_options=scripts(custom(limits), seen, mode)) as (app, tid, *_):
        app.tasks.control(tid, "start")
        success = mode in ("colours", "empty")
        settled(app.tasks, tid, "completed" if success else "failed")
        rows = receipts(app, tid)
        if not success:
            assert len(seen) == 2 and not rows and not app.assets.counts(tid)
            return
        assert len(seen) == 7 and len(rows) == 3
        title, = [r for r in rows if r["answer"] == "title_present"]
        assert [a["status"] for a in title["audit"]] == ["invalid_arguments", "ok"]
        assert len({a["id"] for r in rows for a in r["audit"]}) == 4
        assert all(not r["candidate"] for r in rows)
        assert any(r["answer"] == ("chapters_0" if mode == "empty" else "chapters_4") for r in rows)


def test_deadlines(monkeypatch):
    from pentora.engine import runtime
    work = WorkExecution(1, None, started=100)
    monkeypatch.setattr(runtime, "monotonic", lambda: 103)
    assert work.deadline(4, 110) == 104
    assert work.deadline(4, 103.5) == 103.5
    work.suspended = 20
    assert work.deadline(4, None) == 124
    monkeypatch.setattr(runtime, "monotonic", lambda: 124)
    with pytest.raises(TimeoutError):
        work.deadline(4, None)


def test_foreign_declaration():
    selector = Listing(view="lines", reverse=True)
    table = custom()
    rows = ("甲",)
    obs = views.project(table.views, rows, selector, ())
    receipt = dict(audit=doc.audit([obs], table.views, 18))
    doc.validate_observations("A1", rows, receipt, table, 18)
    with pytest.raises(Conflict):
        doc.validate_observations("A1", rows, receipt, table, 19)
    with pytest.raises(Conflict):
        doc.validate_observations("A1", rows, receipt, Directory((View("lines", "stats"),)), 18)


@pytest.mark.parametrize("first", ["A1", "B1"])
def test_ordered_delivery(database_dsn, monkeypatch, first):
    from pentora.agent.worker import WorkerAgent

    done, both = asyncio.Event(), asyncio.Event()
    saved = []
    check = WorkerAgent.check_with_control
    read = WorkerAgent._read
    ready = {}

    async def gate(self, ctx, checkpoint):
        ready[ctx.work_id] = ctx.key
        if ctx.key == "S1":
            assert len(saved) == 2
        else:
            if len(ready) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 2)
            if ctx.key != first:
                await asyncio.wait_for(done.wait(), 2)
        return await read(self, ctx, checkpoint)

    async def record(self, wid, checkpoint):
        result = await check(self, wid, checkpoint)
        saved.append(ready[wid])
        done.set()
        return result

    monkeypatch.setattr(WorkerAgent, "_read", gate)
    monkeypatch.setattr(WorkerAgent, "check_with_control", record)
    catalog = DocumentCatalog(version="document-v2")
    with scenario(database_dsn, catalog=catalog, worker_options=options(catalog, [])) as (app, tid, _, calls, _):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "completed")
        assert saved[0] == first and saved[-1] == "S1" and len(calls) == 3


@pytest.mark.parametrize("stage", ["insert_node", "attach_anchors", "add_edge", "update_node"])
def test_graph_rollback(database_dsn, monkeypatch, stage):
    catalog = DocumentCatalog(version="document-v2")
    with scenario(database_dsn, workers=1, catalog=catalog, worker_options=options(catalog, [])) as (app, tid, *_):
        store = app.exploration.store
        triggered = []
        real = getattr(store, stage)

        def fault(conn, *args, **kwargs):
            result = real(conn, *args, **kwargs)
            if conn.execute("SELECT 1 FROM task_asset_links WHERE task_id=%s", (tid,)).fetchone():
                triggered.append(stage)
                raise RuntimeError("synthetic rollback")
            return result

        monkeypatch.setattr(store, stage, fault)
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert triggered == [stage] and not receipts(app, tid) and not app.assets.counts(tid)
        assert all(n["state"] == "open" for n in app.exploration.list_nodes(tid) if n["kind"] == "intent")


@pytest.mark.parametrize("fault", ["unauthorized", "unknown", "budget", "close"])
def test_checkpoint_failure(database_dsn, monkeypatch, fault):
    from pentora.llm.mock import MockLLMProvider
    from pentora.agent.core import AgentSession
    real = AgentSession.run_turn
    closer = MockLLMProvider.aclose
    seen = []
    catalog = DocumentCatalog(version="document-v2")

    def unavailable():
        raise OSError("authorization unavailable")

    async def inject(self, turn):
        result = await real(self, turn)
        if self.scope.role == "worker":
            rt = app.engine.active_runtime
            seen.append(self.scope.work_id)
            if fault == "unauthorized":
                rt.authorize = lambda: False
            if fault == "unknown":
                rt.authorize = unavailable
            if fault == "budget":
                rt.active_work[self.scope.work_id].started -= 121
        return result

    async def close(self):
        await closer(self)
        if fault == "close" and self in opened:
            raise OSError("close failed")

    opened = []
    monkeypatch.setattr(AgentSession, "run_turn", inject)
    monkeypatch.setattr(MockLLMProvider, "aclose", close)
    with scenario(database_dsn, workers=1, catalog=catalog, worker_options=options(catalog, opened)) as (app, tid, *_):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "stopped" if fault == "unauthorized" else "failed")
        assert len(seen) == (2 if fault == "close" else 1)
        assert not receipts(app, tid) and not app.engine.active_runtime


@pytest.mark.parametrize("fault", ["old_batch", "foreign_work", "wrong_parent"])
def test_ineligible_work(database_dsn, monkeypatch, fault):
    from pentora.agent.worker import WorkerAgent
    from pentora.graphs.exploration.service import ExplorationService
    original = WorkerAgent.check_with_control
    snapshot = ExplorationService.planning_snapshot_in
    entered, opened = [], []

    async def substituted(self, wid, checkpoint):
        entered.append(wid)
        if fault == "foreign_work":
            wid += 1000000
        if fault == "old_batch" and len(entered) == 3:
            wid = entered[0]
        return await original(self, wid, checkpoint)

    def stale(self, conn, identity):
        data = snapshot(self, conn, identity)
        if fault == "wrong_parent" and len(entered) == 3:
            data[1]["S1"]["payload"]["parents"] = []
        return data

    monkeypatch.setattr(WorkerAgent, "check_with_control", substituted)
    monkeypatch.setattr(ExplorationService, "planning_snapshot_in", stale)
    catalog = DocumentCatalog(version="document-v2")
    with scenario(database_dsn, workers=1, catalog=catalog, worker_options=options(catalog, opened)) as (app, tid, *_):
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert len(opened) == len(receipts(app, tid)) == (0 if fault == "foreign_work" else 2)


@offline
async def test_confirmed_pause_only(monkeypatch):
    from pentora.engine import runtime
    from pentora.engine import EngineConfig
    rt = runtime.EngineRuntime(1, 2, EngineConfig(), None)
    rt.state = "running"
    work = WorkExecution(3, asyncio.current_task(), started=100)
    rt.active_work[3] = work
    monkeypatch.setattr(runtime, "monotonic", lambda: 101)
    rt.pause()
    assert rt.state == "pausing" and work.paused_at is None
    monkeypatch.setattr(runtime, "monotonic", lambda: 103)
    work.parked = True
    rt._check_pause()
    assert rt.state == "paused" and work.paused_at == 103
    rt.resume()
    assert not rt.gate.is_set()
    monkeypatch.setattr(runtime, "monotonic", lambda: 123)
    rt.gate.set()
    await rt._admit(work=work)
    assert work.deadline(5, None) == 125 and not work.parked


def test_expiry_rolls_back(database_dsn, monkeypatch):
    from pentora.agent.worker import agent
    clock = agent.monotonic
    expired = []
    monkeypatch.setattr(agent, "monotonic", lambda: clock() + (121 if expired else 0))
    catalog = DocumentCatalog(version="document-v2")
    with scenario(database_dsn, workers=1, catalog=catalog, worker_options=options(catalog, [])) as (app, tid, *_):
        write = app.exploration.record_document_result_in

        def cross_deadline(*args, **kwargs):
            expired.append(write(*args, **kwargs))

        monkeypatch.setattr(app.exploration, "record_document_result_in", cross_deadline)
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert expired and not receipts(app, tid) and not app.assets.counts(tid)
