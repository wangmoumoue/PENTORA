"""Compare stored asset identifiers with manually declared task scope."""

from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from ..graphs.asset.models import normalize_domain
from .access import domain_matches, url_rule_matches


def _rule_ids(predicate, rules):
    return [rule["id"] for rule in rules if predicate(rule)]


def review_asset_scope(asset, rules):
    identifiers = []
    asset_type = asset.get("type")
    if asset["domain"] and asset_type in ("root_domain", "subdomain", "service", "endpoint", "app"):
        domain = normalize_domain(asset["domain"])
        identifiers.append({
            "kind": "domain",
            "value": domain,
            "matched_scope_ids": _rule_ids(
                lambda rule: bool(rule["domain"]) and domain_matches(domain, rule), rules,
            ),
        })
    if asset["ip"] and asset_type in ("ip", "service", "endpoint", "app"):
        address = ip_address(asset["ip"])
        identifiers.append({
            "kind": "ip",
            "value": str(address),
            "matched_scope_ids": _rule_ids(
                lambda rule: rule["net"] is not None
                and address.version == rule["net"].version
                and address in rule["net"],
                rules,
            ),
        })
    if asset["c_segment"] and asset_type == "cidr":
        network = ip_network(asset["c_segment"], strict=True)
        identifiers.append({
            "kind": "cidr",
            "value": str(network),
            "matched_scope_ids": _rule_ids(
                lambda rule: rule["net"] is not None
                and network.version == rule["net"].version
                and network.subnet_of(rule["net"]),
                rules,
            ),
        })
    if asset["url"] and asset_type in ("url", "service", "endpoint", "app"):
        url = asset["url"]
        host = urlsplit(url).hostname

        def url_match(rule):
            if rule["url"] is not None and url_rule_matches(rule["url"], url):
                return True
            if host is None:
                return False
            if domain_matches(host, rule):
                return True
            try:
                address = ip_address(host)
            except ValueError:
                return False
            return rule["net"] is not None and address.version == rule["net"].version and address in rule["net"]

        identifiers.append({
            "kind": "url",
            "value": url,
            "matched_scope_ids": _rule_ids(url_match, rules),
        })
    return {
        "asset_id": asset["id"],
        "matches_declared_scope": bool(identifiers) and all(item["matched_scope_ids"] for item in identifiers),
        "identifiers": identifiers,
    }
