"""Task scope matching for manual import and review."""

from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from typing import Literal
from urllib.parse import urlsplit

from ..graphs.asset.models import normalize_domain, normalize_ip, normalize_network, normalize_url


TargetKind = Literal["domain", "ip", "cidr", "url"]


@dataclass(frozen=True)
class Target:
    kind: TargetKind
    value: str


def parse_target(value):
    if not isinstance(value, str):
        raise ValueError("target must be a string")
    value = value.strip()
    if not value:
        raise ValueError("target cannot be empty")
    if "://" in value:
        return Target("url", normalize_url(value))
    if "/" in value:
        return Target("cidr", normalize_network(value))
    try:
        return Target("ip", normalize_ip(value))
    except ValueError:
        return Target("domain", normalize_domain(value))


def domain_matches(host, rule):
    rule_domain = rule["domain"]
    if rule_domain is None:
        return False
    if host == rule_domain:
        return True
    return rule["kind"] in ("domain", "root_domain") and host.endswith("." + rule_domain)


def match_target(rules, target):
    matched = []
    for rule in rules:
        if target.kind == "domain":
            if domain_matches(target.value, rule):
                matched.append(rule["id"])
        elif target.kind == "ip":
            if rule["net"] is not None and ip_address(target.value) in rule["net"]:
                matched.append(rule["id"])
        elif target.kind == "cidr":
            if rule["net"] is not None:
                network = ip_network(target.value, strict=True)
                if network.version == rule["net"].version and network.subnet_of(rule["net"]):
                    matched.append(rule["id"])
        elif target.kind == "url":
            host = urlsplit(target.value).hostname
            if host is None:
                continue
            if domain_matches(host, rule):
                matched.append(rule["id"])
            elif rule["net"] is not None:
                try:
                    address = ip_address(host)
                except ValueError:
                    continue
                if address in rule["net"]:
                    matched.append(rule["id"])
    return sorted(set(matched))


def evaluate_targets(rules, targets):
    decisions = []
    for target in targets:
        matched = match_target(rules, target)
        decisions.append({
            "kind": target.kind,
            "value": target.value,
            "allowed": bool(matched),
            "matched_scope_ids": matched,
        })
    return decisions


def load_scope_rules(conn, task_id):
    task = conn.execute("SELECT company_id FROM tasks WHERE id = %s", (task_id,)).fetchone()
    if task is None:
        return []
    rules = [
        dict(row) for row in conn.execute(
            """
            SELECT id, kind, domain, net, value, company_id, 'task' AS scope
            FROM task_scope
            WHERE task_id = %s AND approved_by_operator
              AND COALESCE(expanded, false) = false
            ORDER BY id
            """, (task_id,),
        )
    ]
    company_ids = set()
    if task["company_id"] is not None:
        company_ids.add(task["company_id"])
    for rule in rules:
        if rule["kind"] == "company" and rule["company_id"] is not None:
            company_ids.add(rule["company_id"])
    if company_ids:
        rules.extend(
            dict(row) for row in conn.execute(
                """
                SELECT id, kind, domain, net, value, company_id, 'company' AS scope
                FROM company_scope
                WHERE company_id = ANY(%s) AND approved_by_operator
                ORDER BY id
                """, (sorted(company_ids),),
            )
        )
    return rules
