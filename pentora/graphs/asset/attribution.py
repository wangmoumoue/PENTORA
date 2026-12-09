"""Resolve asset ownership from declared company scope rules."""

from ipaddress import ip_network


def _unique_company(rows):
    if not rows:
        return None
    best = max(row["specificity"] for row in rows)
    top = [row for row in rows if row["specificity"] == best]
    companies = {row["company_id"] for row in top}
    return top[0]["company_id"] if len(companies) == 1 else None


def _domain_company(conn, domain):
    rows = conn.execute(
        """
        SELECT company_id, length(domain) AS specificity FROM company_scope
        WHERE kind = 'domain' AND domain IS NOT NULL
          AND (%s = domain OR %s LIKE '%%.' || domain)
        ORDER BY length(domain) DESC, company_id
        """, (domain, domain),
    ).fetchall()
    return _unique_company(rows)


def _ip_company(conn, address):
    rows = conn.execute(
        """
        SELECT company_id, masklen(net) AS specificity FROM company_scope
        WHERE kind IN ('ip', 'cidr') AND net IS NOT NULL AND %s::inet <<= net
        ORDER BY masklen(net) DESC, company_id
        """, (address,),
    ).fetchall()
    return _unique_company(rows)


def _network_company(conn, network):
    rows = conn.execute(
        """
        SELECT company_id, masklen(net) AS specificity FROM company_scope
        WHERE kind IN ('ip', 'cidr') AND net IS NOT NULL AND %s::cidr <<= net
        ORDER BY masklen(net) DESC, company_id
        """, (network,),
    ).fetchall()
    return _unique_company(rows)


def _icp_company(conn, icp):
    rows = conn.execute(
        """
        SELECT company_id, length(value) AS specificity FROM company_scope
        WHERE kind = 'icp' AND value = %s
        ORDER BY length(value) DESC, company_id
        """, (icp,),
    ).fetchall()
    return _unique_company(rows)


def resolve_asset_company(conn, asset, *, task_company_id=None):
    """Return ``(company_id, source)`` for a validated AssetWrite.

    The most specific matching company scope wins. A tie between companies is
    treated as ambiguous and leaves the asset unowned. When the task itself has
    an owning company, it is used as a fallback before storing no owner.
    """
    if asset.root_domain or asset.domain:
        company_id = _domain_company(conn, asset.root_domain or asset.domain)
        if company_id is not None:
            return company_id, "scope"
    if asset.ip:
        company_id = _ip_company(conn, asset.ip)
        if company_id is not None:
            return company_id, "scope"
    if asset.c_segment:
        try:
            network = ip_network(asset.c_segment, strict=True)
        except ValueError:
            network = None
        if network is not None:
            company_id = _network_company(conn, str(network))
            if company_id is not None:
                return company_id, "scope"
    if asset.icp or asset.app_icp:
        company_id = _icp_company(conn, (asset.icp or asset.app_icp).casefold())
        if company_id is not None:
            return company_id, "scope"
    if task_company_id is not None:
        return task_company_id, "scope"
    return None, "explicit"


