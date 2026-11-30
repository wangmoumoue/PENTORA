"""Align asset/task/scope indexes with ARTEX."""

ASSET_INDEX_ALIGNMENT_SCHEMA = (
    """
    CREATE INDEX IF NOT EXISTS idx_companies_nkey ON companies (nkey)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_task_asset_links_asset
        ON task_asset_links (asset_id, task_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_task_asset_links_node ON task_asset_links (source_node_id)
    WHERE source_node_id IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ts_domain ON task_scope (domain)
    WHERE kind IN ('root_domain', 'subdomain')
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ts_net ON task_scope USING GIST (net inet_ops)
    WHERE kind IN ('ip', 'cidr')
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ts_company ON task_scope (company_id)
    WHERE kind = 'company'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sv2_domain ON company_scope (domain)
    WHERE kind = 'domain'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sv2_net ON company_scope USING GIST (net inet_ops)
    WHERE kind IN ('ip', 'cidr')
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sv2_company ON company_scope (company_id)
    """,
)
