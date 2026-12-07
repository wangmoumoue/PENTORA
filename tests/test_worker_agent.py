import json

from conftest import create_task
from pentora.agents.providers.base import LLMResponse
from pentora.agents.worker.worker import Worker
from pentora.tools.executor import ToolExecutor


class FakeChatProvider:
    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="",
                tool_calls=[{
                    "id": "call_hash",
                    "type": "function",
                    "function": {
                        "name": "sha256_text",
                        "arguments": json.dumps({"text": "hello"}),
                    },
                }],
            )
        return LLMResponse(content="已计算 sha256，Intent 完成。", tool_calls=[])


def test_worker_agent_runs_multiple_turns(client):
    task = create_task(client)
    assert client.post(
        f"/api/tasks/{task['id']}/control", json={"action": "start"},
    ).status_code == 200
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "计算 hello 的摘要",
            "tool_key": "sha256_text",
            "arguments": {"text": "hello"},
        },
    ).json()

    provider = FakeChatProvider()
    worker = Worker(
        client.app.state.database,
        provider=provider,
        executor=ToolExecutor(client.app.state.database),
    )
    result = worker.run_agent(
        task["id"], owner="agent-test", intent_id=intent["id"],
    )

    assert result.state == "done", result
    assert result.tool_calls == 1
    assert len(result.usage_ids) == 1
    assert result.summary
    assert provider.calls == 2
    updated = client.get(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}",
    ).json()
    assert updated["state"] == "done"
