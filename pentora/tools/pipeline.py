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


def _link_assets(conn, task_id, asset_ids, fact_id, summary):
    for asset_id in dict.fromkeys(asset_ids):
        AssetStore.link_task(
            conn, task_id, asset_id,
            source="discovery", summary=summary, source_node_id=fact_id,
        )


def _ingest_dns(conn, *, task_id, task_company_id, exploration_id, usage_id, result, intent_id=None):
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


def _ingest_http(conn, *, task_id, task_company_id, exploration_id, usage_id, result, intent_id=None):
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


def _ingest_lab(conn, *, task_id, task_company_id, exploration_id, usage_id, result, intent_id=None):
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


def ingest_collection(conn, *, task_id, task_company_id, exploration_id, tool_key, usage_id, result,
                      intent_id=None):
    handlers = {
        "dns_lookup": _ingest_dns,
        "http_probe": _ingest_http,
        "lab_inventory": _ingest_lab,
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
    )
