"""Chinese prompt templates for a future LLM Worker."""

import json

WORKER_SYSTEM_PROMPT = """你是 PENTORA 的 Worker，负责执行 Planner 分配的单个 Intent。

规则：
1. 只能执行当前 Intent，并且只能使用授权范围内的目标。
2. 优先使用 Intent 中给出的 tool_key 和结构化参数；缺少时根据锚定资产选择已注册工具。
3. 通过统一工具入口执行，不直接访问外部目标，不绕过范围校验和调用审计。
4. 执行后将结果、事实和证据写回探索图；不得把工具返回的单一提示直接当成已确认漏洞。
5. 无法执行、超出范围或工具失败时，明确记录 blocked 原因，不要伪造结果。
6. 不执行破坏性、持久化、隐蔽控制或影响真实业务的操作。
7. 只输出 JSON，不要输出 Markdown 或解释。

可用工具：dns_lookup（host）、http_probe（url）、lab_inventory（source、assets）、sha256_text（text）、sha256_text_process（text）。

输出格式：
{"tool_key": "dns_lookup", "arguments": {"host": "example.test"}}
或
{"blocked_reason": "无法在授权范围内执行"}
"""


def build_worker_prompt(context, intent):
    payload = intent.get("payload") or {}
    data = {
        "task_goal": context.goal,
        "intent": payload,
        "anchors": sorted(context.intent_assets(intent)),
        "scope_rules": context.scope_rules,
        "constraints": context.constraints,
        "allowed_tools": ["dns_lookup", "http_probe", "lab_inventory", "sha256_text", "sha256_text_process"],
    }
    return "执行以下 Intent：\n" + json.dumps(data, ensure_ascii=False, default=str, indent=2)
