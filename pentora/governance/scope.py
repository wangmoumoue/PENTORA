"""Compare stored asset identifiers with manually declared task scope."""

from ipaddress import ip_address

from ..graphs.asset.models import normalize_domain


def review_asset_scope(asset, rules):
    identifiers = []
    if asset["domain"]:
        domain = normalize_domain(asset["domain"])
        identifiers.append({
            "kind": "domain",
            "value": domain,
            "matched_scope_ids": [
                rule["id"] for rule in rules
                if rule["domain"] and (
                    domain == rule["domain"]
                    or (rule["kind"] == "root_domain" and domain.endswith("." + rule["domain"]))
                )
            ],
        })
    if asset["ip"]:
        address = ip_address(asset["ip"])
        identifiers.append({
            "kind": "ip",
            "value": str(address),
            "matched_scope_ids": [
                rule["id"] for rule in rules
                if rule["net"] is not None and address in rule["net"]
            ],
        })
    return {
        "asset_id": asset["id"],
        "matches_declared_scope": bool(identifiers) and all(item["matched_scope_ids"] for item in identifiers),
        "identifiers": identifiers,
    }
