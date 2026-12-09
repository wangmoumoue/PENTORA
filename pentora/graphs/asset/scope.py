"""Persist and match ARTEX company/task scope declarations."""

from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

import publicsuffix2
from psycopg import sql

from ...database import Database
from .models import (
    ScopeWrite, host_network, normalize_domain, normalize_icp, normalize_keyword,
)

MANUAL_TASK_SCOPE_REASON = "manually added on the test assets page"


class CompanyScopeValidationError(ValueError):
    """A reset was rejected because one or more submitted rules are invalid."""


def strip_host_port(value: str) -> str:
    """Drop a trailing :port from a host, IP, or [IPv6]:port value."""
    value = value.strip()
    if value.startswith("["):
        end = value.find("]")
        if end > 0:
            return value[1:end]
        return value
    if value.count(":") == 1:
        host, _, port = value.rpartition(":")
        if port.isdigit():
            return host.strip()
    return value


def _host_from_value(value: str) -> str:
    if value.startswith("*."):
        value = value[2:]
    if "://" in value:
        host = urlsplit(value).hostname
        if not host:
            raise ValueError("scope value has no hostname")
        return normalize_domain(host)
    return normalize_domain(strip_host_port(value))


def registrable_domain(value: str) -> str:
    domain = _host_from_value(value)
    try:
        root = publicsuffix2.get_sld(domain, strict=True)
    except Exception:
        root = None
    return normalize_domain(root) if root else domain


def _parse_network(value: str) -> tuple[str, str] | None:
    text = value.strip()
    if "/" in text:
        try:
            network = ip_network(text, strict=False)
        except ValueError:
            return None
        return "cidr", str(network)
    try:
        address = ip_address(strip_host_port(text))
    except ValueError:
        return None
    return "ip", host_network(str(address))


def _looks_like_ipv4(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 4 and all(part.isdigit() for part in parts)


def _is_ip_literal(value: str) -> bool:
    try:
        ip_address(strip_host_port(value))
    except ValueError:
        return False
    return True


def _classify_company_scope(raw: str) -> dict:
    parsed = _parse_network(raw)
    if parsed is not None:
        return {"kind": parsed[0], "net": parsed[1], "raw": raw}
    if "://" in raw:
        host = urlsplit(raw).hostname or ""
        if _is_ip_literal(host):
            return {"kind": "ip", "net": host_network(host), "raw": raw}
        return {"kind": "domain", "domain": _host_from_value(raw), "raw": raw}
    if "." in raw and not any(char.isspace() for char in raw):
        if _looks_like_ipv4(raw):
            raise ValueError(f"invalid IP address: {raw}")
        return {"kind": "domain", "domain": _host_from_value(raw), "raw": raw}
    lower = raw.casefold()
    if not any(dot in raw for dot in (".", "．", "。")) and ("icp" in lower or "filing" in lower):
        return {"kind": "icp", "value": normalize_icp(raw), "raw": raw}
    return {"kind": "keyword", "value": normalize_keyword(raw), "raw": raw}


def parse_company_scope_entry(kind: str, value: str) -> dict:
    """Return the normalized company_scope payload for one submitted rule."""
    kind = (kind or "").strip().lower()
    raw = value.strip()
    if not raw:
        raise ValueError("value must not be empty")
    if not kind:
        return _classify_company_scope(raw)
    if kind == "domain":
        host = urlsplit(raw).hostname if "://" in raw else raw
        if host and _is_ip_literal(host):
            raise ValueError(f"{raw} is not a valid domain scope")
        return {"kind": "domain", "domain": _host_from_value(raw), "raw": raw}
    if kind in ("ip", "cidr"):
        parsed = _parse_network(raw)
        if parsed is None:
            raise ValueError(f"invalid IP/CIDR: {raw}")
        return {"kind": parsed[0], "net": parsed[1], "raw": raw}
    if kind == "icp":
        return {"kind": "icp", "value": normalize_icp(raw), "raw": raw}
    if kind == "keyword":
        return {"kind": "keyword", "value": normalize_keyword(raw), "raw": raw}
    raise ValueError(f"unsupported company scope kind: {kind}")


def _resolve_company(conn, value: str):
    text = value.strip()
    if text.isdigit():
        row = conn.execute("SELECT id FROM companies WHERE id = %s", (int(text),)).fetchone()
        if row is not None:
            return row["id"]
    nkey = " ".join(text.casefold().split())
    row = conn.execute("SELECT id FROM companies WHERE nkey = %s", (nkey,)).fetchone()
    if row is not None:
        return row["id"]
    row = conn.execute("SELECT id FROM companies WHERE lower(name) = lower(%s)", (text,)).fetchone()
    return row["id"] if row is not None else None


def parse_task_scope_value(conn, kind: str, value: str) -> dict:
    """Return the normalized task_scope payload for one operator rule."""
    kind = (kind or "").strip().lower()
    raw = value.strip()
    if not raw:
        raise ValueError("value must not be empty")
    if kind == "domain":
        kind = "root_domain"
    if kind == "company":
        company_id = _resolve_company(conn, raw)
        if company_id is None:
            raise ValueError(f"company does not exist: {raw}")
        return {"kind": "company", "company_id": company_id}
    if kind == "root_domain":
        return {"kind": "root_domain", "domain": registrable_domain(raw)}
    if kind == "subdomain":
        return {"kind": "subdomain", "domain": _host_from_value(raw)}
    if kind in ("ip", "cidr"):
        parsed = _parse_network(raw)
        if parsed is None:
            raise ValueError(f"invalid IP/CIDR: {raw}")
        return {"kind": parsed[0], "net": parsed[1]}
    if kind == "icp":
        return {"kind": "icp", "value": normalize_icp(raw)}
    if kind == "keyword":
        return {"kind": "keyword", "value": normalize_keyword(raw)}
    raise ValueError(f"unsupported task scope kind: {kind}")


def add_manual_task_scope(conn, task_id, *, kind, domain=None, net=None, value=None,
                          reason=MANUAL_TASK_SCOPE_REASON):
    """Insert one unapproved task scope rule; return True when it was created.

    Used by batch asset registration. Operator endpoints must use
    :func:`add_operator_task_scope` so the rule is marked approved.
    """
    row = conn.execute(
        """
        INSERT INTO task_scope (task_id, kind, domain, net, value, reason, source)
        VALUES (%s, %s, %s, %s, %s, %s, 'manual')
        ON CONFLICT DO NOTHING
        RETURNING id
        """, (task_id, kind, domain, net, value, reason),
    ).fetchone()
    return row is not None


TASK_SCOPE_UPSERT = """
INSERT INTO task_scope (
    task_id, kind, company_id, domain, net, value, source, reason, expanded, approved_by_operator
) VALUES (%s, %s, %s, %s, %s, %s, 'manual', %s, false, true)
ON CONFLICT (
    task_id, kind, COALESCE(domain, ''), COALESCE(net::text, ''),
    COALESCE(company_id, 0), COALESCE(value, '')
) DO UPDATE SET approved_by_operator = TRUE, source = 'manual', expanded = FALSE
RETURNING *
"""


def snapshot_company_egress(conn, task_id: int, company_id: int) -> None:
    """Freeze the operator-approved inventory a company grant covers."""
    conn.execute(
        """
        INSERT INTO task_scope_egress(task_id, kind, value, company_id)
        SELECT %s, entry.kind, entry.value, entry.company_id
        FROM (
            SELECT 'domain' AS kind, lower(trim(domain)) AS value, company_id
            FROM company_scope
            WHERE company_id = %s AND kind = 'domain'
              AND COALESCE(domain, '') <> '' AND approved_by_operator
            UNION ALL
            SELECT 'cidr', net::text, company_id
            FROM company_scope
            WHERE company_id = %s AND kind IN ('ip', 'cidr')
              AND net IS NOT NULL AND approved_by_operator
        ) AS entry
        WHERE entry.value <> ''
        ON CONFLICT DO NOTHING
        """, (task_id, company_id, company_id),
    )


def add_operator_task_scope(conn, task_id: int, kind: str, value: str, reason: str = "") -> dict:
    """Add or promote one operator-approved task scope rule."""
    rule = parse_task_scope_value(conn, kind, value)
    row = conn.execute(
        TASK_SCOPE_UPSERT,
        (
            task_id, rule["kind"], rule.get("company_id"), rule.get("domain"),
            rule.get("net"), rule.get("value"), reason,
        ),
    ).fetchone()
    if rule["kind"] == "company" and rule.get("company_id"):
        snapshot_company_egress(conn, task_id, rule["company_id"])
    return row


def task_scope_record(row) -> dict:
    """Serialize a task_scope row like ARTEX's TaskScope JSON."""
    record = {"id": row["id"], "task_id": row["task_id"], "kind": row["kind"]}
    if row.get("company_id") is not None:
        record["company_id"] = row["company_id"]
    if row.get("domain"):
        record["domain"] = row["domain"]
    if row.get("net") is not None:
        record["net"] = str(row["net"])
    if row.get("value"):
        record["value"] = row["value"]
    if row.get("company_name"):
        record["company_name"] = row["company_name"]
    record["source"] = row["source"]
    if row.get("reason"):
        record["reason"] = row["reason"]
    if row.get("expanded"):
        record["expanded"] = True
    record["approved_by_operator"] = row["approved_by_operator"]
    return record


def _insert_company_scope_rule(conn, company_id: int, rule: dict, reason: str, approved: bool) -> bool:
    action = (
        "DO UPDATE SET approved_by_operator = TRUE "
        "WHERE NOT company_scope.approved_by_operator"
    ) if approved else "DO NOTHING"
    if rule["kind"] == "domain":
        query = (
            "INSERT INTO company_scope(company_id, kind, domain, raw, reason, approved_by_operator) "
            "VALUES (%s, 'domain', %s, %s, %s, %s) "
            "ON CONFLICT ON CONSTRAINT uq_sv2_domain " + action + " RETURNING id"
        )
        params = (company_id, rule["domain"], rule["raw"], reason, approved)
    elif rule["kind"] in ("ip", "cidr"):
        query = (
            "INSERT INTO company_scope(company_id, kind, net, raw, reason, approved_by_operator) "
            "VALUES (%s, %s, %s::cidr, %s, %s, %s) "
            "ON CONFLICT ON CONSTRAINT uq_sv2_net " + action + " RETURNING id"
        )
        params = (company_id, rule["kind"], rule["net"], rule["raw"], reason, approved)
    else:
        query = (
            "INSERT INTO company_scope(company_id, kind, value, raw, reason, approved_by_operator) "
            "VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (company_id, kind, value) WHERE kind IN ('icp', 'keyword') "
            + action + " RETURNING id"
        )
        params = (company_id, rule["kind"], rule["value"], rule["raw"], reason, approved)
    return conn.execute(query, params).fetchone() is not None


def recompute_company_attribution(conn) -> None:
    """Rebuild scope-derived asset ownership after company scope changes."""
    conn.execute(
        "UPDATE assets SET company_id = NULL, company_source = 'scope' WHERE company_source = 'scope'"
    )
    conn.execute(
        """
        WITH matched AS (
            SELECT DISTINCT ON (a.id) a.id AS asset_id, cs.company_id
            FROM assets a
            JOIN company_scope cs ON cs.kind = 'domain' AND a.root_domain = cs.domain
            WHERE a.company_id IS NULL
              AND a.type IN ('root_domain', 'subdomain', 'service', 'endpoint')
              AND a.root_domain IS NOT NULL
            ORDER BY a.id, length(cs.domain) DESC, cs.company_id
        )
        UPDATE assets a SET company_id = matched.company_id, company_source = 'scope'
        FROM matched WHERE a.id = matched.asset_id
        """
    )
    conn.execute(
        """
        WITH matched AS (
            SELECT DISTINCT ON (a.id) a.id AS asset_id, cs.company_id
            FROM assets a
            JOIN company_scope cs ON cs.kind IN ('ip', 'cidr') AND cs.net >>= try_inet(a.ip)
            WHERE a.company_id IS NULL
              AND a.type IN ('ip', 'subdomain', 'service', 'endpoint')
              AND a.ip IS NOT NULL
            ORDER BY a.id, masklen(cs.net) DESC, cs.company_id
        )
        UPDATE assets a SET company_id = matched.company_id, company_source = 'scope'
        FROM matched WHERE a.id = matched.asset_id
        """
    )
    conn.execute(
        """
        WITH matched AS (
            SELECT DISTINCT ON (a.id) a.id AS asset_id, cs.company_id
            FROM assets a
            JOIN company_scope cs ON cs.kind = 'icp' AND (
                lower(regexp_replace(COALESCE(a.icp, ''), '[[:space:]]+', '', 'g')) = cs.value
                OR lower(regexp_replace(COALESCE(a.app_icp, ''), '[[:space:]]+', '', 'g')) = cs.value
            )
            WHERE a.company_id IS NULL
              AND (COALESCE(a.icp, '') <> '' OR COALESCE(a.app_icp, '') <> '')
            ORDER BY a.id, cs.company_id
        )
        UPDATE assets a SET company_id = matched.company_id, company_source = 'scope'
        FROM matched WHERE a.id = matched.asset_id
        """
    )


def add_company_scope(conn, company_id: int, inputs, reason: str = "", reset: bool = False) -> dict:
    """Add or replace operator-approved company scope rules."""
    rules, errors = [], []
    for kind, value in inputs:
        try:
            rules.append(parse_company_scope_entry(kind, value))
        except ValueError as exc:
            errors.append(f"{value}: {exc}")
    if reset and errors:
        raise CompanyScopeValidationError(
            f"company scope contains {len(errors)} invalid rules; the existing scope was not overwritten"
        )
    if reset:
        conn.execute("DELETE FROM company_scope WHERE company_id = %s", (company_id,))
    added = skipped = 0
    needs_attribution = False
    for rule in rules:
        if _insert_company_scope_rule(conn, company_id, rule, reason, True):
            added += 1
            needs_attribution = needs_attribution or rule["kind"] != "keyword"
        else:
            skipped += 1
    if needs_attribution or reset:
        recompute_company_attribution(conn)
    result = {"added": added, "skipped": 0 if reset else skipped, "invalid": len(errors)}
    if errors:
        result["errors"] = errors
    return result


class ScopeStore:
    """Compatibility wrapper for the remaining target-import and read paths."""

    def __init__(self, db: Database, *, company: bool):
        self.db = db
        self.company = company
        self.table = sql.Identifier("company_scope" if company else "task_scope")
        self.owner_column = sql.Identifier("company_id" if company else "task_id")
        self.owner_table = sql.Identifier("companies" if company else "tasks")

    def list(self, owner_id, after_id, limit):
        with self.db.connect() as conn:
            owner = conn.execute(
                sql.SQL("SELECT id FROM {} WHERE id = %s").format(self.owner_table), (owner_id,),
            ).fetchone()
            if owner is None:
                return None
            rows = conn.execute(
                sql.SQL("SELECT * FROM {} WHERE {} = %s AND id > %s ORDER BY id LIMIT %s").format(
                    self.table, self.owner_column,
                ), (owner_id, after_id, limit),
            ).fetchall()
            return [self.present(row) for row in rows]

    @staticmethod
    def present(row):
        row = dict(row)
        if row.get("net") is not None:
            row["net"] = str(row["net"])
        kind = row["kind"]
        if kind in ("domain", "root_domain", "subdomain"):
            row["value"] = row["domain"]
        elif kind == "ip":
            row["value"] = row["net"].split("/", 1)[0]
        elif kind == "cidr":
            row["value"] = row["net"]
        if kind == "root_domain":
            row["kind"] = "domain"
        return row

    def save_in(self, conn, owner_id, body: ScopeWrite, *, source="manual", approved_by_operator=False):
        if self.company:
            rule = parse_company_scope_entry(body.kind, body.value)
            _insert_company_scope_rule(conn, owner_id, rule, body.reason, approved_by_operator)
            if rule["kind"] != "keyword":
                recompute_company_attribution(conn)
            return self._select_company_rule(conn, owner_id, rule)
        kind = "root_domain" if body.kind == "domain" else body.kind
        rule = parse_task_scope_value(conn, kind, body.value)
        row = conn.execute(
            """
            INSERT INTO task_scope (task_id, kind, company_id, domain, net, value, source, reason,
                                    approved_by_operator)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (
                task_id, kind, COALESCE(domain, ''), COALESCE(net::text, ''),
                COALESCE(company_id, 0), COALESCE(value, '')
            ) DO UPDATE SET
                reason = EXCLUDED.reason,
                approved_by_operator = task_scope.approved_by_operator OR EXCLUDED.approved_by_operator,
                source = CASE WHEN EXCLUDED.approved_by_operator THEN 'manual' ELSE task_scope.source END
            RETURNING *
            """,
            (
                owner_id, rule["kind"], rule.get("company_id"), rule.get("domain"),
                rule.get("net"), rule.get("value"), source, body.reason, approved_by_operator,
            ),
        ).fetchone()
        return row

    @staticmethod
    def _select_company_rule(conn, company_id, rule):
        if rule["kind"] == "domain":
            return conn.execute(
                "SELECT * FROM company_scope WHERE company_id = %s AND domain = %s",
                (company_id, rule["domain"]),
            ).fetchone()
        if rule["kind"] in ("ip", "cidr"):
            return conn.execute(
                "SELECT * FROM company_scope WHERE company_id = %s AND net = %s::cidr",
                (company_id, rule["net"]),
            ).fetchone()
        return conn.execute(
            "SELECT * FROM company_scope WHERE company_id = %s AND kind = %s AND value = %s",
            (company_id, rule["kind"], rule["value"]),
        ).fetchone()

    def delete(self, owner_id, scope_id):
        with self.db.connect() as conn:
            return conn.execute(
                sql.SQL("DELETE FROM {} WHERE {} = %s AND id = %s RETURNING id").format(
                    self.table, self.owner_column,
                ), (owner_id, scope_id),
            ).fetchone()
