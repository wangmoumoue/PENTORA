"""合成文档的模型契约和 SDK 模拟传输。"""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from pentora.agent.core import (
    AgentSession, CoreError, MockCall, MockTool, SessionScope, TranscriptStore, TurnInput,
)
from pentora.agent.goals import DocumentCase, GoalBatchDraft, GoalError
from pentora.agent.goals.models import validate_candidates
from pentora.agent.goals.prompt import TEMPLATE, user_message
from pentora.llm import LLMError, OpenAIProvider, ProviderConfig
from pentora.llm.models import validate_output

TITLE = "核对合成文档A的标题是否存在"
COUNT = "统计合成文档B的章节数量"
CASE = DocumentCase(TITLE+"；"+COUNT+"。", "合成文档库\n禁止修改原件",
                    (("合成文档库", "subdomain", "docs.example.org"),), (("deny", "禁止修改原件"),))


def draft(*pairs):
    return dict(goals=[dict(text=text, source_quote=text, source_field="goal", category=category,
                            vulnclass="", scope_refs=["S1"]) for text, category in pairs],
                constraints=[dict(source_field="description", source_quote="禁止修改原件",
                                  kind="deny", matched_ref="C1")],
                scope_mentions=[dict(source_field="description", source_quote="合成文档库", matched_ref="S1")],
                needs_review=False, review_codes=[])


def batch():
    return draft((TITLE, "核对"), (COUNT, "计数"))


def encode(data):
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize("goal,items", [
    ("读取合成文档A，核对文档A的标题是否存在。", [("核对文档A的标题是否存在", "核对")]),
    (CASE.goal, [(TITLE, "核对"), (COUNT, "计数")]),
    (TITLE+"；统计合成文档A的字数", [(TITLE, "核对"), ("统计合成文档A的字数", "计数")]),
    ("汇总合成文档A和B的标题", [("汇总合成文档A和B的标题", "汇总")]),
])
def test_semantic_vectors(goal, items):
    result = validate_candidates(validate_output(encode(draft(*items)), GoalBatchDraft), replace(CASE, goal=goal))
    assert [(r["text"], r["category"]) for r in result] == items
    assert all(not r["vulnclass"] for r in result)


@pytest.mark.parametrize("issue", ["empty", "duplicate", "overflow", "extra", "bool", "scope", "invented",
                                   "omitted", "conflict", "quote", "mixed", "review", "label", "field"])
def test_invalid_batch(issue):
    data = batch()
    rows = data["goals"]
    if issue == "empty":
        rows.clear()
    elif issue == "duplicate":
        rows.append(rows[0])
    elif issue == "overflow":
        rows.extend(rows[:1]*7)
    elif issue == "extra":
        rows[0]["task_id"] = 8
    elif issue == "bool":
        data["needs_review"] = 0
    elif issue == "scope":
        rows[0]["scope_refs"] = ["S2"]
    elif issue == "invented":
        data["scope_mentions"][0]["source_quote"] = "其他库"
    elif issue == "omitted":
        data["constraints"].clear()
    elif issue == "conflict":
        data["constraints"][0]["kind"] = "allow"
    elif issue == "quote":
        rows[0]["source_quote"] = "伪造"
    elif issue == "mixed":
        rows[1]["text"] = ""
    elif issue == "review":
        data["review_codes"] = ["ambiguous"]
    elif issue == "label":
        rows[0]["vulnclass"] = "invented"
    elif issue == "field":
        rows[0]["source_field"] = "description"
    with pytest.raises((GoalError, ValueError)):
        validate_candidates(validate_output(encode(data), GoalBatchDraft), CASE)


def response(data):
    return httpx.Response(200, json={
        "id": "synthetic", "object": "chat.completion", "created": 1, "model": "local",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": encode(data)},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
    })


@pytest.mark.parametrize("status,code", [(200, None), (401, "authentication"),
                                         (403, "permission"), (503, "upstream")])
@pytest.mark.parametrize("endpoint", ["https://model.invalid/v1", "https://api.deepseek.com"])
def test_core_transport(tmp_path, caplog, endpoint, status, code):
    requests = []
    def handler(req):
        requests.append(json.loads(req.content))
        return response(batch()) if not code else httpx.Response(status, json={"error": "PRIVATE"})
    async def exercise():
        scope = SessionScope(namespace="local", owner_id="review", conversation_id="doc", role="goals",
                             task_id=1, exploration_id=2, run_id=3, source="openai",
                             template_id="goals", template_version="v1")
        store = TranscriptStore(tmp_path)
        with pytest.raises(CoreError):
            store.create(scope)
        async with OpenAIProvider(ProviderConfig("local", profile_id=3), api_key="synthetic-key",
                                  base_url=endpoint, transport=httpx.MockTransport(handler)) as p:
            for invalid in (dict(store=store), dict(tools=[MockTool({"a": "x"})])):
                with pytest.raises(CoreError):
                    await AgentSession.create(scope, p, TEMPLATE, **invalid)
            async with await AgentSession.create(scope, p, TEMPLATE) as session:
                with pytest.raises(CoreError, match="tool_denied"):
                    await session.run_turn(TurnInput("test", mock_call=MockCall("document_lookup", {})))
                turn = TurnInput(user_message(CASE, {}), output=GoalBatchDraft)
                if code:
                    with pytest.raises(LLMError, match=code):
                        await session.run_turn(turn)
                    assert session.snapshot().error == code and session.snapshot().attempts == 1
                else:
                    result = await session.run_turn(turn)
                    assert result.response.profile_id == 3 and result.response.source == "openai"
                    assert result.response.request_id == turn.context.request_id
                    assert session.snapshot().usage.input.known_sum == 12
                    assert len(validate_candidates(result.response.parsed, CASE)) == 2
        assert p._client.is_closed()
    asyncio.run(exercise())
    req, = requests
    assert req["response_format"]["type"] == ("json_object" if "deepseek" in endpoint else "json_schema")
    assert [m["role"] for m in req["messages"]] == ["system", "user"]
    assert "docs.example.org" not in str(req)
    assert all(x not in caplog.text for x in ("PRIVATE", "synthetic-key", TITLE))


@pytest.mark.parametrize("items", [
    [(TITLE, "核对")], [(TITLE, "计数"), (COUNT, "计数")],
    [(CASE.goal[:-1], "核对")], [("合成文档A", "核对"), (COUNT, "计数")],
])
def test_reject_partial_or_misclassified(items):
    with pytest.raises(GoalError):
        validate_candidates(validate_output(encode(draft(*items)), GoalBatchDraft), CASE)


def test_explicit_rule_in_goal():
    from pentora.agent.goals.prompt import template_for
    from pentora.tasks.runtime import RuntimeConfig

    case = replace(CASE, goal=TITLE+"；禁止修改原件。", description="合成文档库")
    config = RuntimeConfig(None, None, (("subdomain", "docs.example.org"),), case.constraints)
    case.check(case, config)
    assert template_for(case).version == "v1.rules"
    result = draft((TITLE, "核对"))
    with pytest.raises(GoalError, match="constraint_review"):
        validate_candidates(result, case)
    result["constraints"][0]["source_field"] = "goal"
    assert validate_candidates(result, case)[0]["text"] == TITLE
    for bad in (replace(case, goal=case.goal+"允许另一项操作"),
                replace(case, description="合成文档库\n禁止导出"),
                replace(case, constraints=(("allow", "禁止修改原件"),))):
        with pytest.raises(GoalError):
            bad.check(bad, replace(config, constraints=bad.constraints))
