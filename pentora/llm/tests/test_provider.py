"""通过事件控制调用顺序，不依赖固定休眠。"""

import asyncio
from functools import wraps

import pytest
from pydantic import BaseModel, ConfigDict

from pentora.llm import CallContext, LLMError, LLMRequest, Message, ProviderConfig, TokenUsage
from pentora.llm.mock import MockLLMProvider, MockScript


def scenario(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        async def bounded():
            async with asyncio.timeout(5):
                await fn(*args, **kwargs)
        asyncio.run(bounded())
    return run


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    count: int


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[Entry]


def request(name="a", output=None):
    return LLMRequest([Message("user", name)], output=output)


def invoke(provider, key, body=None):
    return asyncio.create_task(provider.complete(body or request(key), CallContext(key)))


def script(key):
    return MockScript(request(key), key, usage=TokenUsage(ord(key), 0),
                      entered=asyncio.Event(), release=asyncio.Event(), exited=asyncio.Event(),
                      cancel_seen=asyncio.Event(), cleanup_release=asyncio.Event())


@pytest.mark.parametrize("config", [
    {"max_output_tokens": True}, {"max_in_flight": 0}, {"model": " "}, {"profile_id": -1},
    {"timeout_seconds": float("nan")}, {"timeout_seconds": float("inf")}, {"max_response_bytes": 0},
])
def test_config(config):
    with pytest.raises(LLMError, match="invalid_config"):
        ProviderConfig(**{"model": "local", **config})


@scenario
async def test_isolation_and_admission():
    a, b, c = map(script, "abc")
    scripts = dict(a=a, b=b, c=c)
    async with MockLLMProvider(ProviderConfig("local"), scripts) as p:
        scripts.clear()
        first, second = invoke(p, "a"), invoke(p, "b")
        await a.entered.wait()
        await b.entered.wait()
        third = invoke(p, "c")
        with pytest.raises(LLMError, match="timeout") as e:
            await p.complete(request("d"), CallContext("d", asyncio.get_running_loop().time() + 0.03))
        assert e.value.stage == "admission"
        assert "c" in p._calls and not c.entered.is_set()
        with pytest.raises(LLMError, match="duplicate_request"):
            await p.complete(request(), CallContext("a"))
        b.release.set()
        await c.entered.wait()
        assert b.exited.is_set() and not first.done()
        c.release.set()
        assert (await third).text == "c"
        assert (await second).usage == TokenUsage(98, 0)
        a.release.set()
        result = await first
        assert result.source == "mock" and result.request_id == result.text == "a"
        assert result.usage == TokenUsage(97, 0)
        assert not p._calls


@scenario
async def test_cancel_holds_slot_until_actual_exit():
    a, b = script("a"), script("b")
    async with MockLLMProvider(ProviderConfig("local", max_in_flight=1), dict(a=a, b=b)) as p:
        first = invoke(p, "a")
        await a.entered.wait()
        second = invoke(p, "b")
        first.cancel()
        await a.cancel_seen.wait()
        first.cancel()
        assert not first.done() and not b.entered.is_set()
        a.cleanup_release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await b.entered.wait()
        assert a.exited.is_set()
        b.release.set()
        assert (await second).text == "b"


@scenario
async def test_close_pending_and_waiting():
    a, b = script("a"), script("b")
    p = MockLLMProvider(ProviderConfig("local", max_in_flight=1), dict(a=a, b=b))
    first = invoke(p, "a")
    await a.entered.wait()
    second = invoke(p, "b")
    closing = asyncio.create_task(p.aclose())
    await a.cancel_seen.wait()
    assert not closing.done() and not b.entered.is_set()
    with pytest.raises(LLMError, match="closed"):
        await p.complete(request())
    a.cleanup_release.set()
    await asyncio.gather(p.aclose(), closing)
    for task in (first, second):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert a.exited.is_set() and not b.entered.is_set() and not p._calls
    await p.aclose()


@scenario
async def test_timeout_and_wrong_loop():
    a = script("a")
    a.cleanup_release.set()
    async with MockLLMProvider(ProviderConfig("local"), dict(a=a)) as p:
        with pytest.raises(LLMError, match="timeout"):
            await p.complete(request(), CallContext("a", 0))
        assert not a.entered.is_set()
        with pytest.raises(LLMError, match="wrong_loop"):
            await asyncio.to_thread(asyncio.run, p.complete(request()))
        with pytest.raises(LLMError, match="timeout") as e:
            await p.complete(request(), CallContext("a", asyncio.get_running_loop().time() + 0.03))
        assert e.value.stage == "request" and a.exited.is_set() and a.cancel_seen.is_set()


@pytest.mark.parametrize("text", [
    '{"entries":[{"title":"t","count":true}]}', '{"entries":[],"extra":1}',
    '{"entries":[],"entries":[]}', '{"entries":[{"count":2}]}', '[]', '{"entries":[]} tail',
    '{"entries":[{"title":"t","count":NaN}]}', '{"entries":[{"title":"t","count":1,"x":3}]}',
])
@scenario
async def test_invalid_output(text):
    body = request(output=Document)
    usage = TokenUsage(2, 3)
    async with MockLLMProvider(ProviderConfig("local"), {"a": MockScript(body, text, usage=usage)}) as p:
        with pytest.raises(LLMError, match="invalid_output") as exc:
            await p.complete(body, CallContext("a"))
        assert exc.value.usage == usage and exc.value.__context__ is None


@scenario
async def test_limits_and_faults():
    inputs = [Message("user", "a")]
    body = LLMRequest(inputs)
    inputs.clear()
    assert body == request()
    scripts = {
        "a": MockScript(body, error="rate_limited"), "b": MockScript(body, "甲乙"),
        "c": MockScript(body, "abc", "length"), "d": MockScript(body, " "),
        "e": MockScript(request(output=Document), "{}", "length"),
    }
    async with MockLLMProvider(ProviderConfig("local", max_response_bytes=4), scripts) as p:
        for key, code in (("z", "script_mismatch"), ("a", "rate_limited"),
                          ("b", "response_too_large"), ("d", "protocol"), ("e", "invalid_output")):
            with pytest.raises(LLMError, match=code):
                await p.complete(body if key != "e" else scripts[key].expected, CallContext(key))
        assert (await p.complete(body, CallContext("c"))).finish_reason == "length"
        with pytest.raises(LLMError, match="invalid_request"):
            await p.complete(LLMRequest(body.messages, max_output_tokens=9999))


@scenario
async def test_shutdown_cleanup_survives_deadline():
    a = script("a")
    p = MockLLMProvider(ProviderConfig("local"), {"a": a})
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 0.05
    job = asyncio.create_task(p.complete(request(), CallContext("a", deadline)))
    await a.entered.wait()
    closing = asyncio.create_task(p.aclose())
    await a.cancel_seen.wait()
    passed = asyncio.Event()
    loop.call_at(deadline + 0.01, passed.set)
    await passed.wait()
    try:
        assert not a.exited.is_set() and not closing.done()
    finally:
        a.cleanup_release.set()
        await closing
        with pytest.raises(asyncio.CancelledError):
            await job


@scenario
async def test_schema_rejected_before_send():
    class Loose(BaseModel):
        name: str

    async with MockLLMProvider(ProviderConfig("local"), {}) as p:
        with pytest.raises(LLMError, match="invalid_schema"):
            await p.complete(request(output=Loose))
