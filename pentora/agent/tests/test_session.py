"""通过本地 Mock 剧本及显式同步点验证完整回合。"""

import asyncio
import threading
from dataclasses import replace
from functools import wraps

import pytest
from pydantic import BaseModel, ConfigDict

from pentora.agent.core import (
    AgentSession, ContextPolicy, CoreError, MockCall, MockTool, Permission, PromptTemplate,
    SessionScope, TranscriptStore, TurnInput,
)
from pentora.agent.core import context, transcript
from pentora.llm import CallContext, LLMError, LLMRequest, Message, ProviderConfig, TokenUsage
from pentora.llm.mock import MockLLMProvider, MockScript

SCOPE = SessionScope(namespace="local", owner_id="test", task_id=1, exploration_id=2,
                     role="main", segment=0, conversation_id="chat", template_id="fixture",
                     template_version="v1")
TEMPLATE = PromptTemplate("fixture", "v1", "fixture:v1")
SYSTEM = Message("system", "fixture:v1")


def scenario(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        async def run():
            async with asyncio.timeout(8):
                await fn(*args, **kwargs)
        asyncio.run(run())
    return wrapper


def turn(key="a", text="q", **kwargs):
    return TurnInput(text, CallContext(key), **kwargs)


def script(text="q", reply="yes", **kwargs):
    return MockScript(LLMRequest([SYSTEM, Message("user", text)]), reply, **kwargs)


def provider(**scripts):
    return MockLLMProvider(ProviderConfig("local"), scripts)


def options(tmp_path, p, **kwargs):
    return dict(scope=SCOPE, template=TEMPLATE, provider=p, store=TranscriptStore(tmp_path)) | kwargs


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title_present: bool


@pytest.mark.parametrize("limit,mode,expected", [
    (113, "mock_summary", 113), (96, "trim", 56), (96, "mock_summary", 88),
    (87, "mock_summary", 56), (55, "mock_summary", None),
])
@scenario
async def test_three_turns(tmp_path, limit, mode, expected):
    first = (Message("user", "sample-a|mock|present=true|length=3"),
             Message("assistant", '{"title_present":true}'))
    second = (Message("user", "check:sample-a"), Message("assistant", "sample-a:present"))
    last = Message("user", "confirm:sample-a")
    summary = Message("user", "[mock unverified] sample-a:title")
    prefix = {113: first, 88: (summary,), 56: (), None: ()}[expected]
    a = MockScript(LLMRequest((SYSTEM, first[0]), output=Answer), first[1].content, usage=TokenUsage(12, 4))
    b = MockScript(LLMRequest((SYSTEM, *first, second[0])), second[1].content, usage=TokenUsage(20, 6))
    c = MockScript(LLMRequest((SYSTEM, *prefix, *second, last)), "confirmed-a", usage=TokenUsage(18, 3))
    async with provider(a=a, b=b, c=c) as p:
        opts = options(tmp_path, p, tools=[MockTool({"sample-a": "示例甲"})],
                       permission=Permission(SCOPE, {"document_lookup"}, {"sample-a"}))
        async with await AgentSession.create(**opts, max_turns_per_run=2) as s:
            call = MockCall("document_lookup", {"document_id": "sample-a"})
            one = await s.run_turn(turn("a", "sample-a", mock_call=call, output=Answer))
            assert one.response.parsed["title_present"] is True and one.context_stats.used_bytes == 45
            two = await s.run_turn(turn("b", second[0].content))
            assert two.context_stats.used_bytes == 81 and two.revision == 2
            with pytest.raises(CoreError, match="turn_limit"):
                await s.run_turn(turn("c"))
        assert not s.history()
        with pytest.raises(CoreError, match="history_unavailable"):
            await AgentSession.restore(**(opts | {"permission": Permission(SCOPE)}))
        async with await AgentSession.restore(**opts, policy=ContextPolicy(mode, 1, limit, 32)) as r:
            assert r.instance_id != s.instance_id and r.snapshot().run_accepted == 0
            assert (await r.run_turn(turn("a", "changed"))).response is None
            assert r.snapshot().run_accepted == 0 and r.history() == first + second
            if not expected:
                with pytest.raises(CoreError, match="context_too_large"):
                    await r.run_turn(turn("c", last.content))
                assert r.snapshot().attempts == 2 and r.history() == first + second
                return
            result = await r.run_turn(turn("c", last.content))
            assert result.context_stats.used_bytes == expected
            assert result.context_stats.degraded == (limit == 87)
        async with await AgentSession.restore(**opts) as restored:
            assert restored.history() == first + second + (last, Message("assistant", "confirmed-a"))
            state = restored.snapshot()
            assert state.revision == state.completed == state.attempts == 3
            assert (state.usage.input.known_sum, state.usage.output.known_sum) == (50, 13)
            assert summary.content.encode() not in next(tmp_path.glob("*.json")).read_bytes()


@scenario
async def test_main_reopen_and_limit(tmp_path):
    pair = (Message("user", "q"), Message("assistant", "yes"))
    second = MockScript(LLMRequest((SYSTEM, *pair, pair[0])), error="timeout", usage=TokenUsage(9))
    async with provider(a=script(), b=second) as p:
        opts = options(tmp_path, p, store=TranscriptStore(tmp_path, max_records=2))
        async with await AgentSession.create(**opts) as s:
            await s.run_turn(turn(turn_id="ticket1"))
            with pytest.raises(CoreError, match="turn_limit"):
                await s.run_turn(turn("b"))
        async with await AgentSession.restore(**opts) as r:
            with pytest.raises(LLMError, match="timeout"):
                await r.run_turn(turn("b", turn_id="ticket2"))
        path = next(tmp_path.glob("*.json"))
        data = path.read_bytes()
        async with await AgentSession.restore(**opts) as r:
            assert r.history() == pair and r.snapshot().append_blocked
            assert (await r.run_turn(turn("b"))).outcome == "timeout"
            assert r.snapshot().usage.input.known_sum == 9
            with pytest.raises(CoreError, match="history_full"):
                await r.run_turn(turn("c"))
            assert r.snapshot().run_accepted == 0
        opts["scope"] = SCOPE.model_copy(update={"segment": 1, "conversation_id": "new"})
        async with await AgentSession.create(**opts) as fresh:
            assert (await fresh.run_turn(turn())).revision == 1
        assert path.read_bytes() == data


@scenario
async def test_capacity(tmp_path):
    text = '中"\n'*400
    async with provider(a=script(text, "z"*5000)) as p:
        opts = options(tmp_path, p, store=TranscriptStore(tmp_path, 1800))
        async with await AgentSession.create(**opts) as s:
            with pytest.raises(CoreError, match="history_full"):
                await s.run_turn(turn(text=text))
            assert not s.snapshot().run_accepted
        opts["store"] = TranscriptStore(tmp_path, 4000)
        async with await AgentSession.restore(**opts) as s:
            with pytest.raises(CoreError, match="history_full"):
                await s.run_turn(turn(text=text))
            assert s.snapshot().attempts == 1 and s.snapshot().completed == 0
        async with await AgentSession.restore(**opts) as r:
            assert r.snapshot().append_blocked and not r.history()
            assert (await r.run_turn(turn())).outcome == "history_full"


@pytest.mark.parametrize("phase", ["failed", "truncated", "structured", "denied"])
@scenario
async def test_non_success(tmp_path, phase, caplog):
    secret = "private-marker"
    call = MockCall("document_lookup", {"document_id": "a"})
    req = LLMRequest([SYSTEM, Message("user", secret+"|mock|present=true|length=1")],
                     output=Answer if phase == "structured" else None)
    a = MockScript(req, "bad", error="transport" if phase == "failed" else None,
                   reason="length" if phase == "truncated" else "stop", usage=TokenUsage(0, 3))
    async with provider(a=a) as p:
        opts = options(tmp_path, p, tools=[MockTool({"a": "a"})],
                       permission=None if phase == "denied" else Permission(SCOPE, {"document_lookup"}, {"a"}))
        async with await AgentSession.create(**opts) as s:
            with pytest.raises((CoreError, LLMError)) as exc:
                await s.run_turn(turn(text=secret, mock_call=call, output=req.output))
            assert exc.value.code == dict(failed="transport", truncated="truncated",
                                          structured="invalid_output", denied="tool_denied")[phase]
            assert not s.history() and secret not in str(exc.value) + repr(s.snapshot()) + caplog.text
        lease = opts["store"].restore(SCOPE)
        row, = lease.records
        assert row.audit.end == ("denied" if phase == "denied" else "success")
        assert row.attempted == (phase != "denied")
        assert secret not in lease.path.read_text()
        opts["store"].release(lease)


@scenario
async def test_parallel_sessions(tmp_path):
    a = script(entered=asyncio.Event(), release=asyncio.Event())
    b = script("other", "B")
    async with provider(a=a, b=b) as p:
        opts = options(tmp_path, p)
        other = SCOPE.model_copy(update={"conversation_id": "other", "owner_id": "other"})
        async with await AgentSession.create(**opts) as first, await AgentSession.create(
                **(opts | {"scope": other})) as second:
            task = asyncio.create_task(first.run_turn(turn()))
            await a.entered.wait()
            try:
                with pytest.raises(CoreError, match="busy"):
                    await first.run_turn(turn("another"))
                with pytest.raises(CoreError, match="busy"):
                    await AgentSession.restore(**opts)
                assert (await second.run_turn(turn("b", "other"))).response.text == "B"
                assert not first.history() and first.snapshot().state == "busy"
            finally:
                a.release.set()
            assert (await task).response.text == "yes"
            assert first.history() != second.history()
            assert not p._calls


@scenario
async def test_cancel_provider_and_close(tmp_path):
    a = script(entered=asyncio.Event(), release=asyncio.Event(), cancel_seen=asyncio.Event(),
               cleanup_release=asyncio.Event(), exited=asyncio.Event())
    async with provider(a=a, b=script()) as p:
        opts = options(tmp_path, p)
        s = await AgentSession.create(**opts)
        task = asyncio.create_task(s.run_turn(turn()))
        await a.entered.wait()
        task.cancel()
        await a.cancel_seen.wait()
        close = asyncio.create_task(s.aclose())
        try:
            with pytest.raises(CoreError, match="busy"):
                await AgentSession.restore(**opts)
            assert not task.done() and not close.done() and not a.exited.is_set()
            close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close
        finally:
            a.cleanup_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(s.aclose(), s.aclose())
        assert a.exited.is_set() and not p._calls and s.snapshot().state == "closed"
        async with await AgentSession.restore(**opts) as r:
            assert (await r.run_turn(turn())).outcome == "cancelled"
            assert r.snapshot().usage.input.missing_count == 1
            assert (await r.run_turn(turn("b"))).revision == 2


@pytest.mark.parametrize("phase", ["open", "before_replace", "after_replace"])
@scenario
async def test_cancel_disk(tmp_path, monkeypatch, phase):
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = transcript.os.replace
    def paused(*args):
        if phase != "before_replace":
            original(*args)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        if phase == "before_replace":
            original(*args)
    async with provider(a=script(usage=TokenUsage(2, 1))) as p:
        opts = options(tmp_path, p)
        s = None if phase == "open" else await AgentSession.create(**opts)
        monkeypatch.setattr(transcript.os, "replace", paused)
        job = asyncio.create_task(AgentSession.create(**opts) if not s else s.run_turn(turn()))
        await entered.wait()
        job.cancel()
        try:
            with pytest.raises(CoreError, match="busy"):
                await AgentSession.restore(**opts)
            assert not job.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await job
        if s:
            assert s.snapshot().revision == 1
            await s.aclose()
        async with await AgentSession.restore(**opts) as r:
            assert r.snapshot().completed == int(bool(s))
            if s:
                assert (await r.run_turn(turn())).response is None
                assert r.snapshot().usage.input.known_sum == 2


@pytest.mark.parametrize("mode", ["cancel", "unexpected", "miss", "controlled"])
@scenario
async def test_summary_interruption(tmp_path, monkeypatch, mode):
    def fail(*args):
        if mode == "cancel":
            raise asyncio.CancelledError
        if mode == "controlled":
            raise context.SummaryUnavailable
        if mode == "unexpected":
            raise RuntimeError("private")
        return None
    monkeypatch.setattr(context, "mock_summary", fail)
    async with provider(a=script("q"*50), b=script(), c=script()) as p:
        opts = options(tmp_path, p, policy=ContextPolicy("mock_summary", 0, 20))
        async with await AgentSession.create(**(opts | {"policy": ContextPolicy()})) as s:
            await s.run_turn(turn(text="q"*50))
        async with await AgentSession.restore(**opts, max_turns_per_run=2) as r:
            if mode in ("miss", "controlled"):
                assert (await r.run_turn(turn("b"))).context_stats.degraded
            else:
                with pytest.raises(asyncio.CancelledError if mode == "cancel" else CoreError):
                    await r.run_turn(turn("b"))
                assert r.snapshot().attempts == 1 and r.snapshot().state == "idle"
                monkeypatch.setattr(context, "mock_summary", lambda *_: None)
                assert (await r.run_turn(turn("c"))).revision == 3


@scenario
async def test_fault_blocks_writes(tmp_path, monkeypatch):
    async with provider(a=script(usage=TokenUsage(3))) as p:
        opts = options(tmp_path, p)
        async with await AgentSession.create(**opts) as s:
            def fail(*args):
                raise OSError
            monkeypatch.setattr(transcript, "_sync_dir", fail)
            with pytest.raises(CoreError, match="commit_unknown"):
                await s.run_turn(turn())
            assert not s.history() and s.snapshot().pending_usage.input_tokens == 3
            with pytest.raises(CoreError, match="faulted"):
                await s.run_turn(turn("b"))
        monkeypatch.undo()
        async with await AgentSession.restore(**opts) as r:
            assert r.snapshot().usage.input.known_sum == 3
            assert (await r.run_turn(turn())).response is None


@scenario
async def test_loop_and_repeated_close(tmp_path):
    async with provider(a=script()) as p:
        opts = options(tmp_path, p)
        s = await AgentSession.create(**opts)
        with pytest.raises(CoreError, match="wrong_loop"):
            await asyncio.to_thread(lambda: asyncio.run(s.run_turn(turn())))
        await s.aclose()
        for _ in range(10):
            async with await AgentSession.restore(**opts) as r:
                assert not r.history()
        async with await AgentSession.create(SCOPE, p, TEMPLATE) as t:
            assert (await t.run_turn(turn())).revision is None
            assert not t.snapshot().pending_usage


@scenario
async def test_business_failure_no_replay(tmp_path):
    # 模拟上层校验失败。会话层不持有业务事务或写图回调。
    async with provider(a=script(reply="other-task")) as p:
        opts = options(tmp_path, p)
        published = []
        async with await AgentSession.create(**opts) as s:
            result = await s.run_turn(turn())
            if result.response.text == "this-task":
                published.append(result.response.text)
        async with await AgentSession.restore(**opts) as r:
            assert not published and r.history()[-1].content == "other-task"
            assert (await r.run_turn(turn())).response is None
            assert r.snapshot().attempts == 1 and r.snapshot().run_accepted == 0


@scenario
async def test_close_while_in_provider(tmp_path):
    a = script(entered=asyncio.Event(), release=asyncio.Event())
    async with provider(a=a) as p:
        opts = options(tmp_path, p)
        s = await AgentSession.create(**opts)
        task = asyncio.create_task(s.run_turn(turn()))
        await a.entered.wait()
        close = asyncio.create_task(s.aclose())
        try:
            with pytest.raises(CoreError, match="busy"):
                await AgentSession.restore(**opts)
            assert s.snapshot().state == "closing"
            with pytest.raises(CoreError, match="closing"):
                await s.run_turn(turn("late"))
        finally:
            a.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await close
        async with await AgentSession.restore(**opts) as r:
            assert not r.history() and (await r.run_turn(turn())).outcome == "cancelled"


@scenario
async def test_shared_provider_limit():
    a = script(entered=asyncio.Event(), release=asyncio.Event())
    b = script(entered=asyncio.Event())
    async with MockLLMProvider(ProviderConfig("local", max_in_flight=1), {"a": a, "b": b}) as p:
        async with await AgentSession.create(SCOPE, p, TEMPLATE) as left, await AgentSession.create(
                SCOPE.model_copy(update={"conversation_id": "right"}), p, TEMPLATE) as right:
            task = asyncio.create_task(left.run_turn(turn()))
            await a.entered.wait()
            admitted = asyncio.Event()
            async def submit():
                admitted.set()
                return await right.run_turn(turn("b"))
            queued = asyncio.create_task(submit())
            await admitted.wait()
            try:
                assert right.snapshot().state == "busy" and not b.entered.is_set()
                assert set(p._calls) == {"a", "b"}
            finally:
                a.release.set()
            await asyncio.gather(task, queued)
            assert b.entered.is_set() and not p._calls


@scenario
async def test_waiter_timeout_and_duplicates(tmp_path):
    a = script(entered=asyncio.Event(), release=asyncio.Event())
    async with provider(a=a) as p:
        async with await AgentSession.create(**options(tmp_path, p)) as s:
            task = asyncio.create_task(s.run_turn(turn()))
            await a.entered.wait()
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(task), timeout=0)
                assert s.snapshot().state == "busy" and not task.done()
            finally:
                a.release.set()
            assert (await task).revision == 1
            assert (await s.run_turn(turn(text="replacement"))).response is None
            assert s.history()[0].content == "q" and s.snapshot().run_accepted == 1


@scenario
async def test_reject_invalid_dependencies_before_open(tmp_path):
    async with provider() as p:
        opts = options(tmp_path, p)
        for changes in (dict(provider=object()), dict(template=replace(TEMPLATE, version="v2")),
                        dict(permission=Permission(SCOPE.model_copy(update={"owner_id": "x"})))):
            with pytest.raises(CoreError, match="invalid_session"):
                await AgentSession.create(**(opts | changes))
        assert not list(tmp_path.iterdir())


@scenario
async def test_session_storage_failure_before_replace(tmp_path, monkeypatch):
    async with provider(a=script(error="transport", usage=TokenUsage(2, 0))) as p:
        opts = options(tmp_path, p)
        async with await AgentSession.create(**opts) as s:
            def fail(*args):
                raise OSError
            monkeypatch.setattr(transcript.os, "replace", fail)
            with pytest.raises(CoreError, match="write_failed") as caught:
                await s.run_turn(turn())
            assert caught.value.original == "transport"
            assert s.snapshot().pending_usage == TokenUsage(2, 0)
            assert s.snapshot().state == "faulted" and s.snapshot().revision == 0
        async with await AgentSession.restore(**opts) as r:
            assert not r.history() and r.snapshot().attempts == 0
