"""Context rendering shared by Main Agent and planner tests."""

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
