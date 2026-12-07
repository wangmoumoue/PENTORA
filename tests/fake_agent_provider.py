import json
import re

from pentora.agents.providers.base import LLMResponse

_URL = re.compile(r"https?://[^\s\"']+")


class FakeAgentProvider:
    """Deterministic chat provider for the ARTEX-aligned agent tests."""

    model = "fake-agent"

    def complete(self, system_prompt, user_prompt, tools=None):
        if "Goals Agent" in system_prompt:
            return LLMResponse(
                content=json.dumps({
                    "goals": [{"summary": "完成授权测试", "detail": "测试目标"}],
                    "constraints": [{"kind": "deny", "text": "不执行破坏性操作"}],
                }),
                tool_calls=[],
            )
        if "Main Agent" in system_prompt:
            return LLMResponse(content="请继续解析 localhost，再根据结果决定下一步。", tool_calls=[])
        return LLMResponse(content="完成。", tool_calls=[])

    def chat(self, messages, tools=None):
        system = str(messages[0].get("content") or "") if messages else ""
        if "PlannerAgent" in system:
            return self._planner(messages)
        if "WorkerAgent" in system:
            return self._worker(messages)
        return LLMResponse(content="完成。", tool_calls=[])

    def _planner(self, messages):
        if any(message.get("role") == "tool" for message in messages):
            return LLMResponse(content="规划完成。", tool_calls=[])

        user = "\n".join(
            str(message.get("content") or "")
            for message in messages if message.get("role") == "user"
        )
        match = _URL.search(user)
        if match:
            tool_key = "http_probe"
            arguments = {"url": match.group(0)}
        elif "localhost" in user:
            tool_key = "dns_lookup"
            arguments = {"host": "localhost"}
        else:
            return LLMResponse(content="没有可规划的授权目标。", tool_calls=[])

        if f'"tool_key": "{tool_key}"' in user:
            return LLMResponse(content="已有该方向的 Intent，停止规划。", tool_calls=[])

        return LLMResponse(
            content="",
            tool_calls=[{
                "id": "fake-add-intent",
                "type": "function",
                "function": {
                    "name": "add_intent",
                    "arguments": json.dumps({
                        "summary": f"{tool_key} 测试目标",
                        "tool_key": tool_key,
                        "arguments": arguments,
                    }),
                },
            }],
        )

    def _worker(self, messages):
        if any(message.get("role") == "tool" for message in messages):
            return LLMResponse(content="Worker 完成。", tool_calls=[])

        user = "\n".join(
            str(message.get("content") or "")
            for message in messages if message.get("role") == "user"
        )
        try:
            payload = json.loads(user.split("执行以下 Intent：", 1)[1])
            intent = payload.get("intent") or {}
            tool_key = intent.get("tool_key")
            arguments = intent.get("arguments") or {}
        except (IndexError, json.JSONDecodeError):
            return LLMResponse(content="没有可执行的工具。", tool_calls=[])
        if not tool_key:
            return LLMResponse(content="没有可执行的工具。", tool_calls=[])
        return LLMResponse(
            content="",
            tool_calls=[{
                "id": "fake-worker-call",
                "type": "function",
                "function": {
                    "name": tool_key,
                    "arguments": json.dumps(arguments),
                },
            }],
        )
