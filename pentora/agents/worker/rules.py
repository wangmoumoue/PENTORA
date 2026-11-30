"""Deterministic first Worker strategy."""

from ..contracts import ToolCall


class RuleBasedWorkerStrategy:
    def choose(self, context, intent):
        payload = intent.get("payload") or {}
        tool_key = payload.get("tool_key")
        arguments = payload.get("arguments")
        if tool_key and isinstance(arguments, dict):
            return ToolCall(tool_key, arguments)
        asset_ids = context.intent_assets(intent)
        assets = {asset["id"]: asset for asset in context.assets}
        for asset_id in sorted(asset_ids):
            asset = assets.get(asset_id)
            if asset is None:
                continue
            if asset["type"] in ("root_domain", "subdomain") and asset.get("domain"):
                return ToolCall("dns_lookup", {"host": asset["domain"]})
            if asset["type"] == "url" and asset.get("url"):
                return ToolCall("http_probe", {"url": asset["url"]})
            if asset["type"] in ("service", "endpoint") and asset.get("url"):
                url = asset["url"]
                if url.lower().startswith(("http://", "https://")):
                    return ToolCall("http_probe", {"url": url})
        return None
