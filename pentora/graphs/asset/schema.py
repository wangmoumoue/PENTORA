"""Asset Graph migration, applied after the task registry."""

ASSET_GRAPH_SCHEMA = (
    """
    CREATE TABLE companies (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL UNIQUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE assets (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        type TEXT NOT NULL CHECK (type IN ('root_domain', 'subdomain', 'ip', 'app', 'service', 'endpoint')),
        identifier TEXT NOT NULL,
        company_id BIGINT REFERENCES companies(id) ON DELETE SET NULL,
        description TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (type, identifier)
    )
    """,
    "CREATE INDEX assets_company_id ON assets (company_id, id)",
    "CREATE INDEX assets_type_id ON assets (type, id)",
    """
    CREATE TABLE asset_relations (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        source_asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
        target_asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
        relation TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK (source_asset_id <> target_asset_id),
        UNIQUE (source_asset_id, target_asset_id, relation)
    )
    """,
    "CREATE INDEX asset_relations_target_id ON asset_relations (target_asset_id, id)",
    "CREATE INDEX asset_relations_source_id ON asset_relations (source_asset_id, id)",
    """
    CREATE TABLE company_scope (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('domain', 'ip', 'cidr')),
        value TEXT NOT NULL,
        reason TEXT NOT NULL,
        UNIQUE (company_id, kind, value)
    )
    """,
    "CREATE INDEX company_scope_company_id ON company_scope (company_id, id)",
    """
    CREATE TABLE task_asset_links (
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
        source_summary TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (task_id, asset_id)
    )
    """,
    "CREATE INDEX task_asset_links_asset_id ON task_asset_links (asset_id)",
    """
    CREATE TABLE task_scope (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('domain', 'ip', 'cidr')),
        value TEXT NOT NULL,
        reason TEXT NOT NULL,
        UNIQUE (task_id, kind, value)
    )
    """,
    "CREATE INDEX task_scope_task_id ON task_scope (task_id, id)",
)

ASSET_DETAILS_SCHEMA = (
    """
    ALTER TABLE assets
        ADD COLUMN domain TEXT,
        ADD COLUMN root_domain TEXT,
        ADD COLUMN ip INET,
        ADD COLUMN c_segment CIDR,
        ADD COLUMN port INTEGER CHECK (port BETWEEN 1 AND 65535),
        ADD COLUMN icp TEXT,
        ADD COLUMN bound_domains TEXT[],
        ADD COLUMN record_type TEXT,
        ADD COLUMN record_value TEXT[],
        ADD COLUMN bundle_id TEXT,
        ADD COLUMN app_name TEXT,
        ADD COLUMN category TEXT,
        ADD COLUMN app_description TEXT,
        ADD COLUMN app_icp TEXT,
        ADD COLUMN url TEXT,
        ADD COLUMN service_type TEXT CHECK (service_type IN ('http', 'other')),
        ADD COLUMN service_name TEXT,
        ADD COLUMN status_code INTEGER CHECK (status_code BETWEEN 100 AND 599),
        ADD COLUMN content_length BIGINT CHECK (content_length >= 0),
        ADD COLUMN page_title TEXT,
        ADD COLUMN technologies TEXT[],
        ADD COLUMN method TEXT,
        ADD COLUMN last_seen TIMESTAMPTZ
    """,
    """
    UPDATE assets SET domain = identifier,
        root_domain = CASE WHEN type = 'root_domain' THEN identifier END
    WHERE type IN ('root_domain', 'subdomain')
    """,
    "UPDATE assets SET ip = identifier::inet WHERE type = 'ip'",
    "CREATE INDEX assets_domain_idx ON assets (domain) WHERE domain IS NOT NULL",
    "CREATE INDEX assets_ip_idx ON assets (ip) WHERE ip IS NOT NULL",
)

ARTEX_ASSET_COLUMNS_SCHEMA = (
    """
    ALTER TABLE assets ADD UNIQUE (id, type)
    """,
    """
    CREATE TABLE asset_api_fields (
        asset_id BIGINT PRIMARY KEY,
        type TEXT NOT NULL,
        identifier TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        UNIQUE (type, identifier),
        FOREIGN KEY (asset_id, type) REFERENCES assets (id, type)
            ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
    )
    """,
    """
    INSERT INTO asset_api_fields (asset_id, type, identifier, description)
    SELECT id, type, identifier, description FROM assets
    """,
    """
    ALTER TABLE assets
        DROP COLUMN identifier,
        DROP COLUMN description,
        ALTER COLUMN ip TYPE TEXT USING host(ip),
        ADD COLUMN company_source TEXT NOT NULL DEFAULT 'explicit' CHECK (company_source IN ('explicit', 'scope')),
        ADD COLUMN task_ids BIGINT[] NOT NULL DEFAULT '{}',
        ADD COLUMN open_ports JSONB[] NOT NULL DEFAULT '{}',
        ADD COLUMN favicon_mmh3 TEXT,
        ADD COLUMN auth JSONB[] NOT NULL DEFAULT '{}',
        ADD COLUMN params JSONB[] NOT NULL DEFAULT '{}',
        ADD COLUMN extra JSONB NOT NULL DEFAULT '{}'
    """,
    """
    UPDATE assets
    SET bound_domains = COALESCE(bound_domains, '{}'),
        technologies = COALESCE(technologies, '{}'),
        last_seen = COALESCE(last_seen, updated_at)
    """,
    """
    ALTER TABLE assets
        ALTER COLUMN bound_domains SET DEFAULT '{}',
        ALTER COLUMN bound_domains SET NOT NULL,
        ALTER COLUMN technologies SET DEFAULT '{}',
        ALTER COLUMN technologies SET NOT NULL,
        ALTER COLUMN last_seen SET DEFAULT now(),
        ALTER COLUMN last_seen SET NOT NULL,
        DROP CONSTRAINT assets_status_code_check,
        DROP CONSTRAINT assets_content_length_check
    """,
    """
    UPDATE assets a SET task_ids = links.task_ids
    FROM (
        SELECT asset_id, array_agg(task_id ORDER BY task_id) AS task_ids
        FROM task_asset_links GROUP BY asset_id
    ) links WHERE links.asset_id = a.id
    """,
    """
    CREATE FUNCTION sync_asset_task_ids() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            UPDATE assets SET task_ids = array_remove(task_ids, OLD.task_id)
            WHERE id = OLD.asset_id;
        ELSE
            UPDATE assets SET task_ids = array_append(task_ids, NEW.task_id)
            WHERE id = NEW.asset_id AND NOT (NEW.task_id = ANY(task_ids));
        END IF;
        RETURN NULL;
    END;
    $$
    """,
    """
    CREATE TRIGGER sync_asset_task_ids
    AFTER INSERT OR DELETE ON task_asset_links
    FOR EACH ROW EXECUTE FUNCTION sync_asset_task_ids()
    """,
    """
    CREATE VIEW asset_api_records AS
    SELECT a.*, f.identifier, f.description
    FROM assets a JOIN asset_api_fields f ON f.asset_id = a.id
    """,
)
