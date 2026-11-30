"""Main Agent: answer operator questions with task context."""

import logging

from .context import load_task_context
from .llm_context import llm_call
from .planner.prompts import render_context
from .store import AgentStore

logger = logging.getLogger(__name__)

MAIN_SYSTEM_PROMPT = """你是 PENTORA 的 Main Agent，负责在任务执行期间与操作者交互。

规则：
1. 基于给定的任务、探索图和约束回答，不要虚构不存在的资产、事实或证据。
2. 不承诺执行未授权操作，不绕过 Planner/Worker 和统一工具入口。
3. 如果操作者补充目标或约束，说明需要写入任务范围或探索约束，而不是假装已经生效。
4. 用中文简洁回答，优先给出下一步可执行建议。
"""


class MainAgent:
    def __init__(self, database, provider=None):
        self.database = database
        self.provider = provider
        self.store = AgentStore(database)

    def message(self, task_id, text):
        context = load_task_context(self.database, task_id)
        prompt = f"{render_context(context)}\n\n操作者消息：{text}"
        if self.provider is not None:
            try:
                with llm_call(task_id, "main_agent"):
                    reply = self.provider.complete(MAIN_SYSTEM_PROMPT, prompt).content.strip()
            except Exception:
                logger.exception("main agent LLM failed", extra={"task_id": task_id})
                reply = self._fallback(context)
        else:
            reply = self._fallback(context)
        with self.database.connect() as conn:
            activity = self.store.log(
                conn, context.exploration_id, "main_message",
                f"操作者：{text[:200]}", detail=reply[:4000],
                node_id=context.open_goal["id"] if context.open_goal else None,
                metadata={"message": text[:4000]},
            )
        return {
            "task_id": task_id,
            "reply": reply,
            "activity_id": activity["id"],
        }

    @staticmethod
    def _fallback(context):
        return (
            f"当前任务目标：{context.goal}。"
            f"已记录 {len(context.goals)} 个目标、{len(context.facts)} 个事实、"
            f"{len(context.intents)} 个 Intent，覆盖 {len(context.covered_asset_ids)} 个资产。"
            "当前未配置可用的 LLM，Main Agent 只返回任务状态摘要。"
        )
