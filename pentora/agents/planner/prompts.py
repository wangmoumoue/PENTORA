"""Chinese prompt templates for a future LLM Planner.

The default Planner is deterministic, but the system prompt and context block
are kept here so the LLM-backed strategy can reuse the same wording.
"""

import json

PLANNER_SYSTEM_PROMPT = """你是 PENTORA 的 Planner，负责在授权范围内把任务目标拆解为可执行的 Intent。

规则：
1. 只规划任务授权范围内、且尚未被事实覆盖的目标。
2. 每个 Intent 必须给出目标、建议工具和结构化参数，不能只输出自然语言建议。
3. 优先补齐缺失的基础信息，避免重复创建已经存在或正在执行的 Intent。
4. 不要执行工具；执行由 Worker 完成。
5. 不得建议越权、破坏性、持久化或影响真实业务的操作。
6. 输出应能追溯到 goal 和已有 fact。
7. 只输出 JSON，不要输出 Markdown 或解释。

可用工具：dns_lookup（参数 host）、http_probe（参数 url）、lab_inventory（参数 source、assets）、sha256_text（参数 text）。

输出格式：
{
  "intents": [
    {
      "summary": "意图摘要",
      "detail": "补充说明",
      "tool_key": "dns_lookup",
      "arguments": {"host": "example.test"},
      "priority": 10,
      "anchor_asset_ids": [1]
    }
  ]
}
"""


def render_context(context, limit=40):
    def payload(node):
        value = node.get("payload") or {}
        return value.get("summary") or value.get("text") or ""

    lines = [
        f"任务目标：{context.goal}",
        f"任务描述：{context.description}",
        f"探索轮次：{context.round_no}",
        "目标节点：",
    ]
    for node in context.goals[:limit]:
        lines.append(f"- [{node['id']}] {node['state']} {payload(node)}")
    lines.append("事实节点：")
    for node in context.facts[:limit]:
        lines.append(f"- [{node['id']}] {node['state']} {payload(node)}")
    lines.append("现有 Intent：")
    for node in context.intents[:limit]:
        lines.append(f"- [{node['id']}] {node['state']} {payload(node)}")
    lines.append("任务资产：")
    for asset in context.assets[:limit]:
        lines.append(
            f"- [{asset['id']}] {asset['type']} {asset.get('identifier') or asset.get('domain') or asset.get('url')}"
        )
    lines.append("任务范围：")
    for rule in context.scope_rules[:limit]:
        lines.append(f"- {rule.get('kind')} {rule.get('domain') or rule.get('net') or rule.get('url') or rule.get('value')}")
    lines.append("约束：")
    for rule in context.constraints[:limit]:
        lines.append(f"- {rule['kind']} {rule['text']}")
    if context.skills:
        lines.append("可用技能：")
        for skill in context.skills[:limit]:
            lines.append(f"- {skill['key']}: {skill['name']} — {skill['description']}")
    return "\n".join(lines)


def build_planner_prompt(context):
    data = {
        "goal": context.goal,
        "description": context.description,
        "round_no": context.round_no,
        "goals": context.goals,
        "facts": context.facts,
        "intents": context.intents,
        "assets": context.assets,
        "scope_rules": context.scope_rules,
        "constraints": context.constraints,
        "skills": context.skills,
    }
    return render_context(context) + "\n\n结构化上下文：\n" + json.dumps(
        data, ensure_ascii=False, default=str, indent=2,
    )
