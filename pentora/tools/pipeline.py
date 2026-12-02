"""Write normalized collection results into the Asset and Exploration graphs."""

from datetime import datetime, timezone
from ipaddress import ip_address
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from ..graphs.asset.models import AssetWrite
from ..graphs.asset.store import AssetStore


def _now():
    return datetime.now(timezone.utc)


def _domain_asset_type(conn, task_id, domain):
    row = conn.execute(
        "SELECT 1 FROM task_scope WHERE task_id = %s AND kind = 'root_domain' AND domain = %s",
        (task_id, domain),
    ).fetchone()
    return "root_domain" if row is not None else "subdomain"


def _host_body(conn, task_id, host, description):
    try:
        address = ip_address(host)
    except ValueError:
        return AssetWrite(
            type=_domain_asset_type(conn, task_id, host),
            identifier=host,
            description=description,
            last_seen=_now(),
        )
    return AssetWrite(type="ip", identifier=str(address), description=description, last_seen=_now())


def _ingest_asset(conn, body, task_company_id, task_id):
    return AssetStore.ingest(
        conn, body, task_company_id=task_company_id, task_id=task_id,
    )


def _record_fact(conn, exploration_id, summary, detail, payload, asset_ids, *,
                 tool_key, usage_id, intent_id=None):
    fact_payload = {
        "summary": summary,
        "detail": detail,
        "tool_key": tool_key,
        "tool_usage_id": usage_id,
        **payload,
    }
    fact = conn.execute(
        """
        INSERT INTO exploration_nodes (
            exploration_id, kind, state, origin, payload, completed_at
        ) VALUES (%s, 'fact', 'confirmed', 'tool', %s, now())
        RETURNING *
        """, (exploration_id, Jsonb(fact_payload)),
    ).fetchone()
    for asset_id in dict.fromkeys(asset_ids):
        conn.execute(
            "INSERT INTO exploration_anchors (node_id, asset_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (fact["id"], asset_id),
        )
    if intent_id is not None:
        conn.execute(
            """
            INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
            VALUES (%s, %s, 'yields', %s)
            ON CONFLICT DO NOTHING
            """, (exploration_id, intent_id, fact["id"]),
        )
    conn.execute(
        """
        INSERT INTO activity (
            exploration_id, node_id, kind, summary, detail, tool, tool_use_id, metadata
        ) VALUES (%s, %s, 'tool_result', %s, %s, %s, %s, %s)
        """, (
            exploration_id, fact["id"], summary, detail, tool_key, str(usage_id),
            Jsonb({"tool_usage_id": usage_id, "asset_ids": list(dict.fromkeys(asset_ids))}),
        ),
    )
    return fact


def _create_finding(conn, *, task_id, exploration_id, usage_id, tool_key, candidate,
                    asset_ids, intent_id=None, fact_id=None, actor="tool"):
    asset_ids = sorted(dict.fromkeys(asset_ids))
    existing = conn.execute(
        """
        SELECT * FROM findings
        WHERE task_id = %s AND vulnclass = %s AND name = %s AND asset_ids = %s
          AND status NOT IN ('false_positive', 'ignored', 'duplicate')
        ORDER BY id DESC LIMIT 1
        """, (
            task_id, candidate.get("vulnclass") or "", candidate.get("name") or "",
            Jsonb(asset_ids),
        ),
    ).fetchone()
    if existing is not None:
        evidence = candidate.get("evidence") or ""
        merged = existing["evidence"] or ""
        if evidence and evidence not in merged:
            merged = f"{merged}\n---\n{evidence}".strip()
        finding = conn.execute(
            """
            UPDATE findings SET
                evidence = %s,
                confidence = GREATEST(confidence, %s),
                trigger = CASE WHEN trigger = '' THEN %s ELSE trigger END,
                summary = CASE WHEN summary = '' THEN %s ELSE summary END,
                updated_at = now()
            WHERE id = %s RETURNING *
            """, (
                merged, int(candidate.get("confidence") or 0), candidate.get("trigger") or "",
                candidate.get("summary") or "", existing["id"],
            ),
        ).fetchone()
        if intent_id is not None:
            conn.execute(
                """
                INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
                VALUES (%s, %s, 'yields', %s) ON CONFLICT DO NOTHING
                """, (exploration_id, intent_id, existing["node_id"]),
            )
        if fact_id is not None:
            conn.execute(
                """
                INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
                VALUES (%s, %s, 'proves', %s) ON CONFLICT DO NOTHING
                """, (exploration_id, fact_id, existing["node_id"]),
            )
        conn.execute(
            """
            INSERT INTO activity (
                exploration_id, node_id, kind, summary, detail, tool, tool_use_id, metadata
            ) VALUES (%s, %s, 'finding_deduplicated', %s, %s, %s, %s, %s)
            """, (
                exploration_id, existing["node_id"], candidate.get("name") or "候选发现",
                "重复检查结果合并到已有 Finding", tool_key, str(usage_id),
                Jsonb({"finding_id": existing["id"], "confidence": finding["confidence"]}),
            ),
        )
        node = conn.execute(
            "SELECT * FROM exploration_nodes WHERE id = %s", (existing["node_id"],),
        ).fetchone()
        return finding, node
    finding_payload = {
        "summary": candidate.get("name") or candidate.get("vulnclass") or "安全候选发现",
        "detail": candidate.get("summary") or "",
        "vulnclass": candidate.get("vulnclass") or "",
        "severity": candidate.get("severity") or "",
        "status": "unconfirmed",
        "confidence": int(candidate.get("confidence") or 0),
        "trigger": candidate.get("trigger") or "",
    }
    node = conn.execute(
        """
        INSERT INTO exploration_nodes (
            exploration_id, kind, state, origin, payload
        ) VALUES (%s, 'finding', 'candidate', 'tool', %s)
        RETURNING *
        """, (exploration_id, Jsonb(finding_payload)),
    ).fetchone()
    for asset_id in dict.fromkeys(asset_ids):
        conn.execute(
            "INSERT INTO exploration_anchors (node_id, asset_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (node["id"], asset_id),
        )
    if intent_id is not None:
        conn.execute(
            """
            INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
            VALUES (%s, %s, 'yields', %s) ON CONFLICT DO NOTHING
            """, (exploration_id, intent_id, node["id"]),
        )
    if fact_id is not None:
        conn.execute(
            """
            INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
            VALUES (%s, %s, 'proves', %s) ON CONFLICT DO NOTHING
            """, (exploration_id, fact_id, node["id"]),
        )
    finding = conn.execute(
        """
        INSERT INTO findings (
            task_id, node_id, vulnclass, name, severity, summary, evidence, worker,
            asset_ids, status, confidence, trigger, verification_status
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'unconfirmed', %s, %s, 'unverified')
        RETURNING *
        """, (
            task_id, node["id"], candidate.get("vulnclass") or "",
            candidate.get("name") or "", candidate.get("severity") or "",
            candidate.get("summary") or "", candidate.get("evidence") or "",
            actor, Jsonb(list(dict.fromkeys(asset_ids))),
            int(candidate.get("confidence") or 0), candidate.get("trigger") or "",
        ),
    ).fetchone()
    conn.execute(
        """
        INSERT INTO activity (
            exploration_id, node_id, kind, summary, detail, tool, tool_use_id, metadata
        ) VALUES (%s, %s, 'finding_candidate', %s, %s, %s, %s, %s)
        """, (
            exploration_id, node["id"], candidate.get("name") or "候选发现",
            candidate.get("summary") or "", tool_key, str(usage_id),
            Jsonb({"finding_id": finding["id"], "confidence": finding["confidence"]}),
        ),
    )
    return finding, node


def _link_assets(conn, task_id, asset_ids, fact_id, summary):
    for asset_id in dict.fromkeys(asset_ids):
        AssetStore.link_task(
            conn, task_id, asset_id,
            source="discovery", summary=summary, source_node_id=fact_id,
        )


def _ingest_dns(conn, *, task_id, task_company_id, exploration_id, usage_id, result, intent_id=None, actor="tool"):
    host = result["host"]
    host_row = _ingest_asset(
        conn, _host_body(conn, task_id, host, "DNS lookup target"), task_company_id, task_id,
    )
    asset_ids = [host_row["id"]]
    addresses = []
    for item in result.get("addresses", []):
        address = item["address"]
        ip_row = _ingest_asset(
            conn,
            AssetWrite(
                type="ip", identifier=address,
                description=f"Resolved from {host}", last_seen=_now(),
            ),
            task_company_id,
            task_id,
        )
        asset_ids.append(ip_row["id"])
        addresses.append(address)
        AssetStore.relate(conn, host_row["id"], ip_row["id"], "resolves_to")
    summary = f"DNS lookup for {host} returned {len(addresses)} address(es)"
    detail = ", ".join(addresses)
    fact = _record_fact(
        conn, exploration_id, summary, detail,
        {"fact_type": "dns_resolution", "host": host, "addresses": addresses},
        asset_ids, tool_key="dns_lookup", usage_id=usage_id, intent_id=intent_id,
    )
    _link_assets(conn, task_id, asset_ids, fact["id"], f"DNS lookup for {host}")
    return {"fact_node_id": fact["id"], "asset_ids": list(dict.fromkeys(asset_ids))}


def _ingest_http(conn, *, task_id, task_company_id, exploration_id, usage_id, result, intent_id=None, actor="tool"):
    url = result["url"]
    host = urlsplit(url).hostname
    url_body = AssetWrite(
        type="url",
        identifier=url,
        description="HTTP probe target",
        status_code=result.get("status_code"),
        content_length=result.get("content_length"),
        page_title=result.get("page_title"),
        technologies=result.get("technologies") or [],
        service_type="http",
        last_seen=_now(),
        extra={
            "server": result.get("server"),
            "location": result.get("location"),
            "truncated": result.get("truncated", False),
        },
    )
    url_row = _ingest_asset(conn, url_body, task_company_id, task_id)
    host_row = _ingest_asset(
        conn, _host_body(conn, task_id, host, f"Host of {url}"), task_company_id, task_id,
    )
    AssetStore.relate(conn, url_row["id"], host_row["id"], "hosted_on")
    summary = f"HTTP probe of {url} returned status {result.get('status_code')}"
    detail = result.get("page_title") or result.get("server") or ""
    fact = _record_fact(
        conn, exploration_id, summary, detail,
        {
            "fact_type": "http_probe",
            "url": url,
            "host": host,
            "status_code": result.get("status_code"),
            "content_type": result.get("content_type"),
            "page_title": result.get("page_title"),
        },
        [url_row["id"], host_row["id"]], tool_key="http_probe", usage_id=usage_id, intent_id=intent_id,
    )
    _link_assets(conn, task_id, [url_row["id"], host_row["id"]], fact["id"], f"HTTP probe of {url}")
    return {"fact_node_id": fact["id"], "asset_ids": [url_row["id"], host_row["id"]]}


def _ingest_lab(conn, *, task_id, task_company_id, exploration_id, usage_id, result, intent_id=None, actor="tool"):
    assets = [AssetWrite.model_validate(item) for item in result["assets"]]
    rows = []
    for body in assets:
        rows.append((body, _ingest_asset(conn, body, task_company_id, task_id)))
    asset_ids = [row["id"] for _, row in rows]
    asset_count = len(dict.fromkeys(asset_ids))
    source = result.get("source", "inline")
    summary = f"Loaded {asset_count} asset(s) from lab inventory {source}"
    fact = _record_fact(
        conn, exploration_id, summary, "",
        {"fact_type": "lab_inventory", "source": source, "asset_count": asset_count},
        asset_ids, tool_key="lab_inventory", usage_id=usage_id, intent_id=intent_id,
    )
    _link_assets(conn, task_id, asset_ids, fact["id"], f"Lab inventory {source}")

    index = {}
    for body, row in rows:
        index[(body.type, body.identifier)] = row
        if body.type in ("root_domain", "subdomain") and body.domain:
            index.setdefault(("domain", body.domain), row)
        if body.type == "ip" and body.ip:
            index.setdefault(("ip", body.ip), row)
        if body.type == "cidr" and body.c_segment:
            index.setdefault(("cidr", body.c_segment), row)
        if body.type == "url" and body.url:
            index.setdefault(("url", body.url), row)

    for body, row in rows:
        if body.type in ("root_domain", "subdomain") and body.root_domain:
            target = index.get(("root_domain", body.root_domain))
            if target is not None:
                AssetStore.relate(conn, row["id"], target["id"], "subdomain_of")
        if body.type == "ip" and body.c_segment:
            target = index.get(("cidr", body.c_segment))
            if target is not None:
                AssetStore.relate(conn, row["id"], target["id"], "in_network")
        if body.type == "url":
            host = urlsplit(body.url).hostname
            target = index.get(("domain", host)) or index.get(("ip", host))
            if target is not None:
                AssetStore.relate(conn, row["id"], target["id"], "hosted_on")
        if body.type in ("service", "endpoint", "app"):
            target = None
            if body.domain:
                target = index.get(("domain", body.domain))
            if target is None and body.ip:
                target = index.get(("ip", body.ip))
            if target is not None:
                AssetStore.relate(conn, row["id"], target["id"], "runs_on")
    return {"fact_node_id": fact["id"], "asset_ids": list(dict.fromkeys(asset_ids))}


def _security_url_assets(conn, *, task_id, task_company_id, result, description):
    url = result["url"]
    host = urlsplit(url).hostname
    url_body = AssetWrite(
        type="url",
        identifier=url,
        description=description,
        status_code=result.get("status_code"),
        page_title=result.get("page_title") or None,
        technologies=[result["server"]] if result.get("server") else [],
        service_type="http",
        last_seen=_now(),
        extra={"security_check": True},
    )
    url_row = _ingest_asset(conn, url_body, task_company_id, task_id)
    host_row = _ingest_asset(
        conn, _host_body(conn, task_id, host, f"Host of {url}"), task_company_id, task_id,
    )
    AssetStore.relate(conn, url_row["id"], host_row["id"], "hosted_on")
    return url_row, host_row


def _ingest_web_security(conn, *, task_id, task_company_id, exploration_id, usage_id, result,
                         intent_id=None, actor="tool"):
    url_row, host_row = _security_url_assets(
        conn, task_id=task_id, task_company_id=task_company_id,
        result=result, description="Web security header check target",
    )
    asset_ids = [url_row["id"], host_row["id"]]
    missing = result.get("missing_headers") or []
    summary = f"Security header check of {result['url']} found {len(missing)} missing header(s)"
    fact = _record_fact(
        conn, exploration_id, summary, ", ".join(missing),
        {
            "fact_type": "security_headers",
            "url": result["url"],
            "status_code": result.get("status_code"),
            "missing_headers": missing,
        },
        asset_ids, tool_key="web_security_headers", usage_id=usage_id, intent_id=intent_id,
    )
    finding_ids = []
    for candidate in result.get("candidates") or []:
        finding, _ = _create_finding(
            conn, task_id=task_id, exploration_id=exploration_id, usage_id=usage_id,
            tool_key="web_security_headers", candidate=candidate, asset_ids=asset_ids,
            intent_id=intent_id, fact_id=fact["id"], actor=actor,
        )
        finding_ids.append(finding["id"])
    _link_assets(conn, task_id, asset_ids, fact["id"], summary)
    return {"fact_node_id": fact["id"], "finding_ids": finding_ids, "asset_ids": asset_ids}


def _ingest_lab_case(conn, *, task_id, task_company_id, exploration_id, usage_id, result,
                     intent_id=None, actor="tool"):
    url_row, host_row = _security_url_assets(
        conn, task_id=task_id, task_company_id=task_company_id,
        result=result, description=f"Lab case {result.get('case')} target",
    )
    asset_ids = [url_row["id"], host_row["id"]]
    summary = (
        f"Lab case {result.get('case')} of {result['url']}: "
        f"{'detected' if result.get('detected') else 'not detected'}"
    )
    fact = _record_fact(
        conn, exploration_id, summary, result.get("evidence") or "",
        {
            "fact_type": "lab_security_case",
            "case": result.get("case"),
            "url": result["url"],
            "detected": result.get("detected"),
            "confidence": result.get("confidence"),
        },
        asset_ids, tool_key="lab_vulnerability_case", usage_id=usage_id, intent_id=intent_id,
    )
    finding_ids = []
    for candidate in result.get("candidates") or []:
        finding, _ = _create_finding(
            conn, task_id=task_id, exploration_id=exploration_id, usage_id=usage_id,
            tool_key="lab_vulnerability_case", candidate=candidate, asset_ids=asset_ids,
            intent_id=intent_id, fact_id=fact["id"], actor=actor,
        )
        finding_ids.append(finding["id"])
    _link_assets(conn, task_id, asset_ids, fact["id"], summary)
    return {"fact_node_id": fact["id"], "finding_ids": finding_ids, "asset_ids": asset_ids}


def _ingest_service_baseline(conn, *, task_id, task_company_id, exploration_id, usage_id, result,
                             intent_id=None, actor="tool"):
    host = result["host"]
    port = result["port"]
    host_row = _ingest_asset(
        conn, _host_body(conn, task_id, host, "Service baseline target"), task_company_id, task_id,
    )
    asset_ids = [host_row["id"]]
    if result.get("reachable"):
        host_fields = {"domain": host} if host_row["type"] in ("root_domain", "subdomain") else {"ip": host}
        service_body = AssetWrite(
            type="service",
            identifier=f"{host}:{port}",
            description="TCP service baseline",
            port=port,
            service_name="tcp",
            service_type="other",
            last_seen=_now(),
            **host_fields,
        )
        service_row = _ingest_asset(conn, service_body, task_company_id, task_id)
        asset_ids.append(service_row["id"])
        AssetStore.relate(conn, service_row["id"], host_row["id"], "runs_on")
    summary = f"Service baseline {host}:{port} reachable={bool(result.get('reachable'))}"
    fact = _record_fact(
        conn, exploration_id, summary, result.get("banner") or "",
        {
            "fact_type": "service_baseline",
            "host": host,
            "port": port,
            "reachable": result.get("reachable"),
            "banner": result.get("banner"),
        },
        asset_ids, tool_key="service_baseline", usage_id=usage_id, intent_id=intent_id,
    )
    _link_assets(conn, task_id, asset_ids, fact["id"], summary)
    return {"fact_node_id": fact["id"], "finding_ids": [], "asset_ids": asset_ids}
def ingest_collection(conn, *, task_id, task_company_id, exploration_id, tool_key, usage_id, result,
                      intent_id=None, actor="tool"):
    handlers = {
        "dns_lookup": _ingest_dns,
        "http_probe": _ingest_http,
        "lab_inventory": _ingest_lab,
        "web_security_headers": _ingest_web_security,
        "service_baseline": _ingest_service_baseline,
        "lab_vulnerability_case": _ingest_lab_case,
    }
    handler = handlers.get(tool_key)
    if handler is None:
        return None
    return handler(
        conn,
        task_id=task_id,
        task_company_id=task_company_id,
        exploration_id=exploration_id,
        usage_id=usage_id,
        result=result,
        intent_id=intent_id,
        actor=actor,
    )
