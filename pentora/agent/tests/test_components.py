from dataclasses import replace

import pytest
from pydantic import ValidationError

from pentora.agent.core import context as ctx
from pentora.agent.core import transcript as disk
from pentora.agent.core.memory import Total, history, usage_tracker
from pentora.agent.core.mock_tool import MockTool, Permission, catalog, declarations, lookup
from pentora.agent.core.models import CoreError, MockCall, SessionScope, TurnInput, TurnRecord
from pentora.agent.core.prompt import PromptTemplate
from pentora.llm import Message, TokenUsage

scope = SessionScope(namespace="test", owner_id="owner", conversation_id="chat", task_id=1,
                     exploration_id=2, role="main", segment=0, template_id="fixture", template_version="v1")


def record(i=1, **kw):
    data = dict(sequence=i, request_id=f"r{i}", timestamp_ms=1, attempted=True, model="local",
                template_version="v1", outcome="success", user_text="a", assistant_text="b")
    return TurnRecord(**(data | kw))


def test_contract():
    for change in (dict(role="worker"), dict(run_id=1), dict(task_id=True), dict(source="remote")):
        with pytest.raises(ValidationError):
            SessionScope(**(scope.model_dump() | change))
    with pytest.raises(ValidationError):
        record(assistant_text=None)
    values = {"name": "test"}
    turn = TurnInput("secret", template_vars=values)
    values.clear()
    assert turn.template_vars["name"] == "test" and "secret" not in repr(turn)
    assert TurnRecord.model_validate_json(record().model_dump_json()) == record()


def test_template():
    t = PromptTemplate("fixture", "v1", "{v}", fields={"v": str}, max_render_bytes=3)
    assert t.render({"v": "{x}"}).content == "{x}"
    for values in ({}, {"v": 1}, {"v": "中文"}, {"v": "a", "extra": "b"}):
        with pytest.raises(CoreError):
            t.render(values)
    for change in (dict(role="user"), dict(body="{v.a}"), dict(body="{v[0]}"), dict(body="{v!s}")):
        with pytest.raises(CoreError):
            replace(t, **change)


def test_history_usage():
    failed = dict(outcome="timeout", user_text=None, assistant_text=None)
    rows = (record(usage=TokenUsage(0, 4, 2)), record(2, usage=TokenUsage(7), **failed),
            record(3, attempted=False, **failed))
    assert history(rows) == (Message("user", "a"), Message("assistant", "b"))
    u = usage_tracker(rows)
    assert u == usage_tracker(rows)
    assert (u.input, u.output, u.cache_read, u.cache_write) == (
        Total(7, 0), Total(4, 1), Total(2, 1), Total(0, 2))


def test_context_boundaries():
    rows = (record(user_text="你好"), record(2))
    system, current = Message("system", "s"), Message("user", "u")
    def view(n):
        return ctx.build_context(scope, rows, system, current, ctx.ContextPolicy(max_input_bytes=n))
    assert view(11).stats.mode == "full"
    assert view(10).messages == (system,) + record(2).messages() + (current,)
    assert view(4).stats.used_bytes == 4
    with pytest.raises(CoreError, match="context_too_large"):
        view(3)
    assert view(11).messages[1].content == "你好"
    with pytest.raises(CoreError):
        ctx.build_context(scope, (), system, Message("user", "中文"), ctx.ContextPolicy(max_input_bytes=6))


def test_token_budget():
    budget = ctx.token_budget(100, 20, 5, 5, 99, ctx.byte_size)
    assert budget.limit == 70
    assert ctx.token_budget(100, 30, 5, 5, 99, ctx.byte_size).limit == 60
    with pytest.raises(CoreError):
        ctx.token_budget(100, 20, 5, 5, 99, None)
    for n, mode in [(67, "full"), (68, "trim")]:
        view = ctx.build_context(scope, (record(),), Message("system", "s"),
                                 Message("user", "a"*n), ctx.ContextPolicy(keep_recent_turns=0), budget)
        assert view.stats.mode == mode


def test_summary(monkeypatch):
    rows = (record(user_text="x"*40), record(2, attempted=False, outcome="turn_failed",
                                            user_text=None, assistant_text=None), record(3))
    calls = []
    item = ctx.Summary(scope, 3, (1,), "[mock unverified] test")
    def fake(s, revision, prefix, limit):
        calls.append((s, revision, prefix, limit))
        return item
    monkeypatch.setattr(ctx, "mock_summary", fake)
    def view(n=40):
        return ctx.build_context(scope, rows, Message("system", "s"), Message("user", "u"),
                                 ctx.ContextPolicy("mock_summary", 1, n, 32))
    assert view().stats.covered == (1,)
    assert calls == [(scope, 3, rows[:1], 32)]
    for change in (dict(source="bad"), dict(scope=None), dict(revision=1), dict(sequences=(1, 3))):
        monkeypatch.setattr(ctx, "mock_summary", lambda *_: replace(item, **change))
        with pytest.raises(CoreError, match="context_invalid"):
            view()
    for text in ("bad", "[mock unverified] " + "x"*40):
        monkeypatch.setattr(ctx, "mock_summary", lambda *_: replace(item, text=text))
        assert view().stats.degraded
    assert view(100).messages[1].content == "x"*40


def test_exclusive_restore(tmp_path):
    store = disk.TranscriptStore(tmp_path, max_records=1)
    lease = store.create(scope)
    assert lease.path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(CoreError, match="busy"):
        store.restore(scope)
    with pytest.raises(CoreError, match="revision_conflict"):
        store.append_turn(lease, 1, record())
    assert store.append_turn(lease, 0, record()) == 1
    with pytest.raises(CoreError, match="history_full"):
        store.append_turn(lease, 1, record(2))
    store.release(lease)
    store.release(lease)
    restored = store.restore(scope)
    assert restored.blocked and restored.records == (record(),)
    store.release(restored)
    with pytest.raises(CoreError, match="already_exists"):
        store.create(scope)
    for change in (dict(owner_id="other"), dict(task_id=3), dict(segment=1), dict(template_version="v2")):
        with pytest.raises(CoreError):
            store.restore(scope.model_copy(update=change))


def test_invalid_history(tmp_path):
    store = disk.TranscriptStore(tmp_path)
    lease = store.create(scope)
    store.release(lease)
    path = lease.path
    for data in (b'{', b'{}', disk._encode(scope, (record(2),)),
                 disk._encode(scope, (record(), record(2, request_id="r1"))),
                 disk._encode(scope, ()).replace(b'"format_version":1', b'"format_version":2'),
                 b' '*(store.max_snapshot_bytes+1)):
        path.write_bytes(data)
        with pytest.raises(CoreError):
            store.restore(scope)
        assert path.read_bytes() == data
    path.unlink()
    path.symlink_to(tmp_path / "missing")
    with pytest.raises(CoreError):
        store.restore(scope)
    with pytest.raises(CoreError):
        disk.TranscriptStore(path)


@pytest.mark.parametrize("fault", ["before", "after", "sync", "temp"])
def test_write_fault(tmp_path, monkeypatch, fault):
    store = disk.TranscriptStore(tmp_path)
    lease = store.create(scope)
    original = disk.os.replace
    def fail(*args, **kwargs):
        if fault == "after":
            original(*args)
        raise OSError
    if fault == "sync":
        monkeypatch.setattr(disk, "_sync_dir", fail)
    elif fault == "temp":
        monkeypatch.setattr(disk.tempfile, "NamedTemporaryFile", fail)
    else:
        monkeypatch.setattr(disk.os, "replace", fail)
    if fault == "after":
        assert store.append_turn(lease, 0, record()) == 1
    else:
        with pytest.raises(CoreError, match="commit_unknown" if fault == "sync" else "write_failed"):
            store.append_turn(lease, 0, record())
    store.release(lease)
    if fault == "sync":
        with pytest.raises(CoreError, match="commit_unknown"):
            store.restore(scope)
        monkeypatch.undo()
    reopened = store.restore(scope)
    assert len(reopened.records) == int(fault in ("after", "sync"))
    store.release(reopened)


def test_tools():
    samples = {"a": "测试", "b": ""}
    tool = MockTool(samples)
    tools = catalog([tool])
    samples.clear()
    with pytest.raises(CoreError):
        catalog([tool, tool])
    with pytest.raises(CoreError):
        MockTool({"a": 123})
    grant = Permission(scope, {"document_lookup"}, {"a", "b", "missing"})
    assert not declarations(tools, Permission(scope), scope)
    for key, n in (("a", 2), ("b", 0)):
        result, audit = lookup(tools, grant, scope, MockCall(tool.name, {"document_id": key}))
        assert audit.end == "success" and result.title_length == n
        assert result.title_present == bool(n)
    for name, doc, permission in ((tool.name, "a", Permission(scope)), ("bad", "a", grant),
                                  (tool.name, "missing", grant), (tool.name, "c", grant)):
        result, audit = lookup(tools, permission, scope, MockCall(name, {"document_id": doc}))
        assert result is None and audit.error == "tool_denied"
    assert lookup(tools, grant, scope, MockCall(tool.name, {"path": "x"}))[1].end == "failed"


def test_capacity_exact_utf8(tmp_path):
    row = record(user_text='中"\n'*50)
    data = disk._encode(scope, (row,))
    small = disk.TranscriptStore(tmp_path, len(data)-1)
    lease = small.create(scope)
    assert not small.fits(lease, row)
    with pytest.raises(CoreError, match="history_full"):
        small.append_turn(lease, 0, row)
    small.release(lease)
    exact = replace(small, max_snapshot_bytes=len(data))
    lease = exact.restore(scope)
    assert exact.append_turn(lease, 0, row) == 1
    assert lease.blocked and lease.path.read_bytes() == data
    exact.release(lease)
    lease = exact.restore(scope)
    assert lease.blocked and lease.records == (row,)
    exact.release(lease)


def test_worker_wrong_run_or_work(tmp_path):
    worker = SessionScope(**(scope.model_dump() | dict(role="worker", segment=None, run_id=1, work_id=2)))
    store = disk.TranscriptStore(tmp_path)
    lease = store.create(worker)
    store.release(lease)
    for change in (dict(run_id=2), dict(work_id=1), dict(exploration_id=3)):
        with pytest.raises(CoreError, match="history_unavailable"):
            store.restore(worker.model_copy(update=change))
