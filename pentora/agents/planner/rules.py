"""Deterministic first Planner strategy.

It mirrors the planning shape of ARTEX: read goals/facts/intents/scope and emit
structured Intent drafts. It intentionally does not call an LLM yet, so the
Agent Engine can be tested deterministically before a model provider is wired.
"""

import json

from ...governance.access import evaluate_targets
from ...tools.base import Target
from ..contracts import IntentDraft

TARGET_TYPES = {"root_domain", "subdomain", "url", "ip"}


def _canonical(arguments):
    return json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)


class RuleBasedPlannerStrategy:
    def __init__(self, max_intents=5):
        self.max_intents = max_intents

    def _existing_keys(self, context):
        keys = set()
        for node in context.intents:
            payload = node.get("payload") or {}
            tool = payload.get("tool_key")
            arguments = payload.get("arguments") or {}
            if tool:
                keys.add((tool, _canonical(arguments)))
        return keys

    def _scope_targets(self, context):
        targets = []
        for rule in context.scope_rules:
            kind = rule.get("kind")
            if kind in ("root_domain", "subdomain", "domain") and rule.get("domain"):
                targets.append(("domain", rule["domain"], None, 10))
            elif kind == "url" and rule.get("url"):
                targets.append(("url", rule["url"], None, 20))
            elif kind == "ip" and rule.get("net"):
                targets.append(("ip", str(rule["net"].network_address), None, 30))
        return targets

    def _asset_targets(self, context):
        covered = context.covered_asset_ids
        targets = []
        for asset in context.assets:
            if asset["id"] in covered:
                continue
            kind = asset["type"]
            if kind in ("root_domain", "subdomain") and asset.get("domain"):
                targets.append(("domain", asset["domain"], asset["id"], 10))
            elif kind == "url" and asset.get("url"):
                targets.append(("url", asset["url"], asset["id"], 20))
            elif kind in ("service", "endpoint") and asset.get("url"):
                url = asset["url"]
                if url.lower().startswith(("http://", "https://")):
                    targets.append(("url", url, asset["id"], 25))
        allowed = []
        for kind, value, asset_id, priority in targets:
            decision = evaluate_targets(context.scope_rules, [Target(kind, value)])[0]
            if decision["allowed"]:
                allowed.append((kind, value, asset_id, priority))
        return allowed

    def plan(self, context):
        existing = self._existing_keys(context)
        targets = self._asset_targets(context) if context.assets else self._scope_targets(context)
        goal_id = context.open_goal["id"] if context.open_goal else None
        drafts = []
        seen = set()
        for kind, value, asset_id, priority in targets:
            if kind == "domain":
                tool_key = "dns_lookup"
                arguments = {"host": value}
                summary = f"解析域名 {value} 的基础 DNS 信息"
            elif kind == "url":
                tool_key = "http_probe"
                arguments = {"url": value}
                summary = f"采集 URL {value} 的基础 HTTP 信息"
            else:
                continue
            key = (tool_key, _canonical(arguments))
            if key in existing or key in seen:
                continue
            seen.add(key)
            drafts.append(IntentDraft(
                summary=summary,
                detail="由规则 Planner 根据任务范围与未覆盖资产生成。",
                tool_key=tool_key,
                arguments=arguments,
                priority=priority,
                anchor_asset_ids=(asset_id,) if asset_id is not None else (),
                goal_node_id=goal_id,
            ))
            if len(drafts) >= self.max_intents:
                break
        return drafts
