"""ARTEX asset uniqueness, indexes and task link synchronization."""

ASSET_ALIGNMENT_SCHEMA = (
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_root_domain  ON assets(domain) WHERE type = 'root_domain'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_ip           ON assets(ip)     WHERE type = 'ip'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_subdomain    ON assets(domain, COALESCE(record_type,'')) WHERE type = 'subdomain'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_app_bundle   ON assets(bundle_id) WHERE type = 'app' AND bundle_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_app_name     ON assets(app_name)  WHERE type = 'app' AND bundle_id IS NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_service_http ON assets(url) WHERE type = 'service' AND service_type = 'http'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_service_other
        ON assets(COALESCE(domain,''), COALESCE(ip,''), port, service_name) WHERE type = 'service' AND service_type = 'other'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_av2_endpoint     ON assets(url, method) WHERE type = 'endpoint'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_company      ON assets(company_id)       WHERE company_id IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_company_type ON assets(company_id, type) WHERE company_id IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_task_ids     ON assets USING GIN(task_ids)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_domain       ON assets(domain)      WHERE domain IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_root_domain  ON assets(root_domain) WHERE root_domain IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_ip           ON assets(ip)          WHERE ip IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_c_segment    ON assets USING GIST(c_segment inet_ops) WHERE c_segment IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_technologies ON assets USING GIN(technologies) WHERE type = 'service'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_bound_domains ON assets USING GIN(bound_domains) WHERE type = 'ip'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_open_ports   ON assets USING GIN(open_ports)    WHERE type = 'ip'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_last_seen    ON assets(last_seen DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_av2_type_seen    ON assets(type, last_seen DESC)
    """,
    "DROP INDEX assets_company_id",
    "DROP INDEX assets_domain_idx",
    "DROP INDEX assets_ip_idx",
    "DROP INDEX assets_type_id",
    """
    ALTER TABLE asset_api_fields DROP CONSTRAINT asset_api_fields_type_identifier_key,
        ADD COLUMN fallback_key TEXT
    """,
    """
    UPDATE asset_api_fields f SET fallback_key = ''
    FROM assets a WHERE a.id = f.asset_id AND (
        (a.type = 'app' AND a.bundle_id IS NULL AND a.app_name IS NULL)
        OR (a.type = 'endpoint' AND (a.url IS NULL OR a.method IS NULL))
        OR (a.type = 'service' AND (
            a.service_type IS NULL
            OR (a.service_type = 'http' AND a.url IS NULL)
            OR (a.service_type = 'other' AND (a.port IS NULL OR a.service_name IS NULL))
        ))
    )
    """,
    """
    ALTER TABLE asset_api_fields ADD CONSTRAINT asset_api_fallback_identity
        UNIQUE (type, identifier, fallback_key)
    """,
    """
    CREATE OR REPLACE VIEW asset_api_records AS
    SELECT a.*, COALESCE(f.identifier, a.domain, a.ip, a.bundle_id, a.app_name, a.url, a.id::text) AS identifier,
        COALESCE(f.description, '') AS description
    FROM assets a LEFT JOIN asset_api_fields f ON f.asset_id = a.id
    """,
    "DROP TRIGGER sync_asset_task_ids ON task_asset_links",
    "DROP FUNCTION sync_asset_task_ids()",
    """
    CREATE TRIGGER trg_av2_upd BEFORE UPDATE ON assets
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
    """
    CREATE FUNCTION sync_task_asset_links() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO task_asset_links (task_id, asset_id, source, source_summary)
        SELECT task.id, NEW.id, 'system', 'auto-associated during task execution'
        FROM unnest(NEW.task_ids) AS requested(task_id)
        JOIN tasks task ON task.id = requested.task_id
        ON CONFLICT (task_id, asset_id) DO NOTHING;

        DELETE FROM task_asset_links link
        WHERE link.asset_id = NEW.id AND NOT (link.task_id = ANY(NEW.task_ids));
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER trg_assets_task_links AFTER INSERT OR UPDATE OF task_ids ON assets
    FOR EACH ROW EXECUTE FUNCTION sync_task_asset_links()
    """,
)

# Conditions mirror the predicates and key columns of the PostgreSQL unique indexes.
IDENTITIES = {
    "uq_av2_root_domain": ("type = 'root_domain' AND domain = %s", ("domain",)),
    "uq_av2_ip": ("type = 'ip' AND ip = %s", ("ip",)),
    "uq_av2_cidr": ("type = 'cidr' AND c_segment = %s", ("c_segment",)),
    "uq_av2_url": ("type = 'url' AND url = %s", ("url",)),
    "uq_av2_subdomain": (
        "type = 'subdomain' AND domain = %s AND COALESCE(record_type, '') = COALESCE(%s, '')",
        ("domain", "record_type"),
    ),
    "uq_av2_app_bundle": ("type = 'app' AND bundle_id = %s", ("bundle_id",)),
    "uq_av2_app_name": ("type = 'app' AND bundle_id IS NULL AND app_name = %s", ("app_name",)),
    "uq_av2_service_http": ("type = 'service' AND service_type = 'http' AND url = %s", ("url",)),
    "uq_av2_service_other": (
        "type = 'service' AND service_type = 'other' AND COALESCE(domain, '') = COALESCE(%s, '') "
        "AND COALESCE(ip, '') = COALESCE(%s, '') AND port = %s AND service_name = %s",
        ("domain", "ip", "port", "service_name"),
    ),
    "uq_av2_endpoint": ("type = 'endpoint' AND url = %s AND method = %s", ("url", "method")),
}


def fallback_key(asset):
    match asset["type"]:
        case "app":
            incomplete = asset["bundle_id"] is None and asset["app_name"] is None
        case "cidr":
            incomplete = asset["c_segment"] is None
        case "url":
            incomplete = asset["url"] is None
        case "endpoint":
            incomplete = asset["url"] is None or asset["method"] is None
        case "service":
            match asset["service_type"]:
                case "http":
                    incomplete = asset["url"] is None
                case "other":
                    incomplete = asset["port"] is None or asset["service_name"] is None
                case _:
                    incomplete = True
        case _:
            incomplete = False
    return "" if incomplete else None
