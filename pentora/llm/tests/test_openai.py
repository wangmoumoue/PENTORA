"""保留官方 SDK 的实际序列化与响应处理，仅替换网络传输。"""

import asyncio
import json
import logging

import httpx
import pytest

from pentora.llm import CallContext, LLMError, LLMRequest, Message, OpenAIProvider, ProviderConfig, TokenUsage
from .test_provider import Document, request, scenario


def provider(handler, **options):
    return OpenAIProvider(ProviderConfig("test-model", profile_id=7, **options),
                          base_url="https://model.invalid/v1", api_key="synthetic-key",
                          transport=httpx.MockTransport(handler))


def response(text, reason="stop", **fields):
    return httpx.Response(200, json={
        "id": "sample", "object": "chat.completion", "created": 1, "model": "test-model-1",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text, **fields},
                     "finish_reason": reason}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
                  "prompt_tokens_details": {"cached_tokens": 3}},
    })


@scenario
async def test_chat_contract(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    for env in ("API_KEY", "ORG_ID", "PROJECT_ID", "BASE_URL", "WEBHOOK_SECRET"):
        monkeypatch.setenv("OPENAI_" + env, "unwanted-setting")
    seen = []

    def handler(req):
        seen.append(req)
        return response('{"entries":[{"title":"private-response","count":1}]}')

    body = LLMRequest([Message("system", "private-header"), Message("user", "private-body")],
                      max_output_tokens=33, output=Document)
    async with provider(handler) as p:
        result = await p.complete(body)
    assert p._client.is_closed() and len(seen) == 1
    req, = seen
    assert req.method == "POST" and str(req.url) == "https://model.invalid/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer synthetic-key"
    assert "unwanted-setting" not in str(dict(req.headers))
    payload = json.loads(req.content)
    assert payload["model"] == "test-model" and payload["stream"] is False
    assert payload["max_completion_tokens"] == 33
    assert payload["messages"] == [{"role": "system", "content": "private-header"},
                                    {"role": "user", "content": "private-body"}]
    fmt = payload["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"]
    assert fmt["json_schema"]["schema"]["$defs"]["Entry"]["additionalProperties"] is False
    assert result.usage == TokenUsage(12, 4, 3, None)
    assert result.profile_id == 7 and result.source == "openai" and result.model == "test-model-1"
    assert result.parsed["entries"][0]["count"] == 1
    with pytest.raises(TypeError):
        result.parsed["entries"][0]["count"] = 2
    for secret in ("synthetic-key", "private-body", "private-response", "private-header"):
        assert secret not in caplog.text + repr(body) + repr(result)


@pytest.mark.parametrize("url,key", [
    ("https://model.invalid", ""), ("https://model.invalid", None),
    ("http://model.invalid", "a"), ("https://u:p@model.invalid", "a"),
    ("https://model.invalid?key=x", "a"), ("https://model.invalid", "a\nb"),
])
@scenario
async def test_invalid_connection(monkeypatch, url, key):
    monkeypatch.setenv("OPENAI_API_KEY", "no-fallback")
    with pytest.raises(LLMError, match="invalid_config"):
        OpenAIProvider(ProviderConfig("local"), api_key=key, base_url=url)


@pytest.mark.parametrize("status,code", [
    (429, "rate_limited"), (401, "authentication"), (403, "permission"), (500, "upstream"),
    (408, "timeout"), (307, "upstream"),
])
@scenario
async def test_no_retry_or_leak(caplog, status, code):
    caplog.set_level(logging.DEBUG)
    attempts = []

    def handler(req):
        attempts.append(req)
        return httpx.Response(status, headers={"location": "https://other.invalid"},
                              json={"error": {"message": "private-upstream"}})

    async with provider(handler) as p:
        with pytest.raises(LLMError, match=code) as e:
            await p.complete(request("private-message"))
    assert len(attempts) == 1 and e.value.__context__ is None
    for marker in ("private-upstream", "synthetic-key", "private-message"):
        assert marker not in caplog.text + str(e.value)


@pytest.mark.parametrize("mode,code", [
    ("timeout", "timeout"), ("disconnect", "transport"), ("refusal", "refused"),
    ("bad_json", "invalid_output"), ("blank", "protocol"), ("tool", "protocol"),
])
@scenario
async def test_failure_mapping(mode, code):
    def handler(req):
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        if mode == "disconnect":
            raise httpx.ConnectError("disconnected")
        if mode == "refusal":
            return response(None, refusal="declined")
        if mode == "bad_json":
            return response("invalid")
        if mode == "tool":
            return response("text", "tool_calls")
        return response(" ")

    async with provider(handler) as p:
        with pytest.raises(LLMError, match=code) as e:
            await p.complete(request(output=Document))
        if mode in ("refusal", "bad_json"):
            assert e.value.usage.output_tokens == 4


@scenario
async def test_sdk_cancel_and_text_isolation():
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def handler(req):
        payload = json.loads(req.content)
        assert "response_format" not in payload
        text = payload["messages"][0]["content"]
        if text == "hold":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()
        return response(text)

    async with provider(handler) as p:
        pending = asyncio.create_task(p.complete(request("hold"), CallContext("a")))
        await entered.wait()
        other = await p.complete(request("other"), CallContext("b"))
        assert other.text == "other" and other.request_id == "b" and other.parsed is None
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert exited.is_set() and not p._calls
        assert (await p.complete(request("next"))).text == "next"


@pytest.mark.parametrize("count", [True, "12", 2.3, -1])
@scenario
async def test_invalid_token_count(count):
    def handler(req):
        data = response("ok").json()
        data["usage"]["prompt_tokens"] = count
        return httpx.Response(200, json=data)

    async with provider(handler) as p:
        with pytest.raises(LLMError, match="protocol"):
            await p.complete(request())


@scenario
async def test_close_failure_is_safe_and_repeatable():
    class BrokenTransport(httpx.MockTransport):
        async def aclose(self):
            raise RuntimeError("private-detail")

    p = OpenAIProvider(ProviderConfig("local"), api_key="k", base_url="https://model.invalid/v1",
                       transport=BrokenTransport(lambda req: response("ok")))
    for _ in range(2):
        with pytest.raises(LLMError, match="cleanup_failed") as e:
            await p.aclose()
        assert e.value.__context__ is None
    with pytest.raises(LLMError, match="closed"):
        await p.complete(request())


@scenario
async def test_missing_usage_and_explicit_zero_are_distinct():
    def handler(req):
        data = response("text", reason="length").json()
        if json.loads(req.content)["messages"][0]["content"] == "unknown":
            del data["usage"]
        else:
            data["usage"] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        return httpx.Response(200, json=data)

    async with provider(handler) as p:
        result = await p.complete(request("unknown"))
        assert result.finish_reason == "length" and result.usage == TokenUsage()
        assert (await p.complete(request("known"))).usage == TokenUsage(0, 0)


@scenario
async def test_deepseek_explicit_key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused")
    path = tmp_path / "dummy.key"
    with pytest.raises(LLMError, match="invalid_config"):
        OpenAIProvider.from_deepseek(path)
    path.write_text("test-only-key\n", encoding="ascii")

    def handler(req):
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        assert req.headers["authorization"] == "Bearer test-only-key"
        payload = json.loads(req.content)
        assert payload["model"] == "deepseek-flash"
        assert payload["max_tokens"] == 2048 and "max_completion_tokens" not in payload
        if "response_format" in payload:
            assert payload["response_format"] == {"type": "json_object"}
            return response('{"entries":"invalid"}')
        return response("ok")

    async with OpenAIProvider.from_deepseek(path, transport=httpx.MockTransport(handler)) as p:
        assert (await p.complete(request())).text == "ok"
        with pytest.raises(LLMError, match="invalid_output"):
            await p.complete(request("JSON", output=Document))


@scenario
async def test_deepseek_json_usage_and_cleanup(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "dummy.key"
    path.write_text("synthetic-deepseek-credential", encoding="ascii")
    calls = []

    def handler(req):
        payload = json.loads(req.content)
        calls.append(payload["model"])
        assert payload["stream"] is False and payload["max_tokens"] == 128
        assert payload["response_format"] == {"type": "json_object"}
        if len(calls) == 1:
            return response('{"entries":[{"title":"example","count":3}]}')
        return httpx.Response(429, json={"error": {"message": "synthetic-private-detail"}})

    async with OpenAIProvider.from_deepseek(
        path, config=ProviderConfig("test-override"), transport=httpx.MockTransport(handler)
    ) as p:
        body = LLMRequest([Message("user", "Return JSON for synthetic-example")], 128, Document)
        result = await p.complete(body)
        assert result.parsed["entries"][0]["count"] == 3
        assert result.usage == TokenUsage(12, 4, 3, None)
        assert result.source == "openai" and result.finish_reason == "stop"
        with pytest.raises(LLMError, match="rate_limited") as exc:
            await p.complete(body)
    assert calls == ["test-override", "test-override"]
    assert p._client.is_closed() and not p._calls
    for marker in ("synthetic-deepseek-credential", "synthetic-private-detail", "synthetic-example"):
        assert marker not in caplog.text + str(exc.value)
