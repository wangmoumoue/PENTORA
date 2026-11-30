"""Exploration Graph schema for manual assessment records."""

EXPLORATION_SCHEMA = (
    """
    CREATE TABLE explorations (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
        description TEXT,
        goal TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'achieved', 'failed')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE exploration_nodes (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        exploration_id BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
        state TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT 'manual',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        completed_at TIMESTAMPTZ,
        UNIQUE (exploration_id, id),
        CHECK (
            (kind = 'goal' AND state IN ('open', 'met', 'abandoned'))
            OR (kind IN ('fact', 'finding') AND state IN ('confirmed', 'dismissed'))
            OR (kind = 'hint' AND state IN ('active', 'consumed'))
        )
    )
    """,
    """
    CREATE TABLE exploration_edges (
        exploration_id BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
        src_id BIGINT NOT NULL,
        dst_id BIGINT NOT NULL,
        rel TEXT NOT NULL CHECK (rel IN ('derived_from', 'proves', 'covers')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (exploration_id, src_id, rel, dst_id),
        CHECK (src_id <> dst_id),
        FOREIGN KEY (exploration_id, src_id) REFERENCES exploration_nodes(exploration_id, id) ON DELETE CASCADE,
        FOREIGN KEY (exploration_id, dst_id) REFERENCES exploration_nodes(exploration_id, id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX exploration_edges_dst ON exploration_edges (exploration_id, dst_id, rel)",
    """
    CREATE TABLE exploration_anchors (
        node_id BIGINT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
        asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
        PRIMARY KEY (node_id, asset_id)
    )
    """,
    "CREATE INDEX exploration_anchors_asset ON exploration_anchors (asset_id, node_id)",
    """
    CREATE TABLE task_constraints (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        exploration_id BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('allow', 'deny')),
        text TEXT NOT NULL CHECK (length(btrim(text)) > 0),
        origin TEXT NOT NULL DEFAULT 'manual',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX task_constraints_exploration ON task_constraints (exploration_id, id)",
    """
    CREATE TABLE activity (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        exploration_id BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
        node_id BIGINT,
        kind TEXT NOT NULL,
        summary TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        metadata JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object'),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        FOREIGN KEY (exploration_id, node_id)
            REFERENCES exploration_nodes(exploration_id, id) ON DELETE SET NULL (node_id)
    )
    """,
    "CREATE INDEX activity_exploration ON activity (exploration_id, id)",
    "CREATE INDEX activity_node ON activity (exploration_id, node_id) WHERE node_id IS NOT NULL",
    """
    CREATE TABLE main_sessions (
        exploration_id BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL CHECK (seq > 0),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (exploration_id, seq)
    )
    """,
    """
    ALTER TABLE task_asset_links ADD CONSTRAINT task_asset_link_source_node
        FOREIGN KEY (source_node_id) REFERENCES exploration_nodes(id) ON DELETE SET NULL
    """,
    """
    INSERT INTO explorations (task_id, description, goal, created_at, updated_at)
    SELECT id, description, goal, created_at, updated_at FROM tasks
    """,
    """
    CREATE FUNCTION create_manual_exploration() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO explorations (task_id, description, goal, created_at, updated_at)
        VALUES (NEW.id, NEW.description, NEW.goal, NEW.created_at, NEW.updated_at);
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER tasks_create_exploration AFTER INSERT ON tasks
    FOR EACH ROW EXECUTE FUNCTION create_manual_exploration()
    """,
    """
    CREATE TRIGGER explorations_updated_at BEFORE UPDATE ON explorations
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
    """
    CREATE TRIGGER exploration_nodes_updated_at BEFORE UPDATE ON exploration_nodes
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
    """
    CREATE TRIGGER task_constraints_updated_at BEFORE UPDATE ON task_constraints
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
)


EXPLORATION_AUDIT_COLUMNS = (
    """
    ALTER TABLE exploration_nodes
        ADD COLUMN priority INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN owner TEXT,
        ADD COLUMN blocked_reason TEXT,
        ADD COLUMN delete_reason TEXT,
        ADD COLUMN content_version INTEGER NOT NULL DEFAULT 0 CHECK (content_version >= 0)
    """,
    """
    ALTER TABLE activity
        ADD COLUMN worker TEXT,
        ADD COLUMN tool TEXT,
        ADD COLUMN tool_use_id TEXT,
        ADD COLUMN is_error BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN input_tokens INTEGER,
        ADD COLUMN output_tokens INTEGER,
        ADD COLUMN cache_read_tokens INTEGER,
        ADD COLUMN cache_write_tokens INTEGER,
        ADD COLUMN main_seg INTEGER
    """,
    "CREATE INDEX activity_exploration_latest ON activity (exploration_id, created_at DESC)",
)


EXPLORATION_COMPATIBILITY_COLUMNS = (
    """
    ALTER TABLE exploration_nodes
        ADD COLUMN cold_since_round BIGINT GENERATED ALWAYS AS (NULL::BIGINT) STORED,
        ADD COLUMN last_heartbeat_at TIMESTAMPTZ GENERATED ALWAYS AS (NULL::TIMESTAMPTZ) STORED,
        ADD COLUMN unclaim_token TEXT GENERATED ALWAYS AS (NULL::TEXT) STORED
    """,
)

# Intents as first-class exploration nodes, execution-result links and evidence
# references. Intent lineage uses goal --spawns--> intent and intent --yields--> fact.
EXPLORATION_INTENT_SCHEMA = (
    """
    ALTER TABLE exploration_nodes DROP CONSTRAINT exploration_nodes_check
    """,
    """
    ALTER TABLE exploration_nodes ADD CONSTRAINT exploration_nodes_check CHECK (
        (kind = 'goal' AND state IN ('open', 'met', 'abandoned'))
        OR (kind = 'intent' AND state IN (
            'open', 'running', 'paused', 'done', 'blocked', 'exhausted', 'stopped', 'deleted'
        ))
        OR (kind IN ('fact', 'finding') AND state IN ('confirmed', 'dismissed', 'origin'))
        OR (kind = 'hint' AND state IN ('active', 'consumed'))
    )
    """,
    """
    CREATE INDEX exploration_nodes_intent_frontier ON exploration_nodes (exploration_id, priority DESC)
    WHERE kind = 'intent' AND state = 'open'
    """,
    """
    CREATE INDEX exploration_nodes_intent_state ON exploration_nodes (exploration_id, state, id)
    WHERE kind = 'intent'
    """,
    """
    ALTER TABLE exploration_edges DROP CONSTRAINT exploration_edges_rel_check
    """,
    """
    ALTER TABLE exploration_edges ADD CONSTRAINT exploration_edges_rel_check
    CHECK (rel IN ('derived_from', 'proves', 'covers', 'spawns', 'yields'))
    """,
    """
    ALTER TABLE tool_usage DROP CONSTRAINT tool_usage_intent_id_check
    """,
    """
    ALTER TABLE tool_usage
        ADD COLUMN node_id BIGINT REFERENCES exploration_nodes(id) ON DELETE SET NULL,
        ADD COLUMN status TEXT NOT NULL DEFAULT 'success' CHECK (status IN ('success', 'error', 'rejected')),
        ADD COLUMN result JSONB CHECK (result IS NULL OR jsonb_typeof(result) = 'object'),
        ADD COLUMN error TEXT,
        ADD COLUMN duration_ms INTEGER CHECK (duration_ms >= 0),
        ADD COLUMN started_at TIMESTAMPTZ,
        ADD COLUMN finished_at TIMESTAMPTZ,
        ADD CONSTRAINT tool_usage_intent_id_fkey
            FOREIGN KEY (intent_id) REFERENCES exploration_nodes(id) ON DELETE SET NULL
    """,
    """
    CREATE INDEX tool_usage_node ON tool_usage (node_id, id) WHERE node_id IS NOT NULL
    """,
    """
    CREATE INDEX tool_usage_intent ON tool_usage (intent_id, id) WHERE intent_id IS NOT NULL
    """,
    """
    CREATE FUNCTION validate_tool_usage_nodes() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.node_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM exploration_nodes
            WHERE id = NEW.node_id AND exploration_id = NEW.exploration_id
        ) THEN
            RAISE EXCEPTION 'tool usage node must belong to the same exploration'
                USING ERRCODE = 'foreign_key_violation';
        END IF;
        IF NEW.intent_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM exploration_nodes
            WHERE id = NEW.intent_id AND exploration_id = NEW.exploration_id AND kind = 'intent'
        ) THEN
            RAISE EXCEPTION 'tool usage intent must be an intent in the same exploration'
                USING ERRCODE = 'foreign_key_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER tool_usage_same_exploration
    BEFORE INSERT OR UPDATE OF node_id, intent_id, exploration_id ON tool_usage
    FOR EACH ROW EXECUTE FUNCTION validate_tool_usage_nodes()
    """,
    """
    CREATE TABLE exploration_evidence_refs (
        node_id BIGINT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        snapshot_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (node_id, snapshot_id),
        FOREIGN KEY (task_id, snapshot_id)
            REFERENCES task_evidence_snapshots(task_id, snapshot_id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX exploration_evidence_refs_task ON exploration_evidence_refs (task_id, snapshot_id)",
    """
    CREATE FUNCTION validate_node_evidence_task() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM exploration_nodes n
            JOIN explorations e ON e.id = n.exploration_id
            WHERE n.id = NEW.node_id AND e.task_id = NEW.task_id
        ) THEN
            RAISE EXCEPTION 'evidence node must belong to the evidence task'
                USING ERRCODE = 'foreign_key_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER exploration_evidence_same_task
    BEFORE INSERT OR UPDATE ON exploration_evidence_refs
    FOR EACH ROW EXECUTE FUNCTION validate_node_evidence_task()
    """,
)
