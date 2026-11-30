"""Offline tool catalog, invocation audit."""

TOOL_FOUNDATION_SCHEMA = (
    """
    CREATE TABLE tools (
        key TEXT PRIMARY KEY,
        system BOOLEAN NOT NULL DEFAULT true,
        description TEXT NOT NULL DEFAULT '',
        schema JSONB NOT NULL DEFAULT '{}',
        agents JSONB NOT NULL DEFAULT '[]' CHECK (agents = '[]'::JSONB),
        enabled BOOLEAN NOT NULL DEFAULT true,
        kind TEXT NOT NULL DEFAULT 'builtin' CHECK (kind = 'builtin'),
        exec JSONB NOT NULL DEFAULT '{}' CHECK (exec = '{}'::JSONB),
        deferred BOOLEAN NOT NULL DEFAULT false CHECK (NOT deferred),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TRIGGER trg_tools_upd BEFORE UPDATE ON tools
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
    """
    CREATE TABLE tool_usage (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT now(),
        tool_key TEXT NOT NULL REFERENCES tools(key),
        agent_key TEXT CHECK (agent_key IS NULL),
        task_id BIGINT REFERENCES tasks(id) ON DELETE CASCADE,
        exploration_id BIGINT REFERENCES explorations(id) ON DELETE CASCADE,
        intent_id BIGINT CHECK (intent_id IS NULL),
        session_id TEXT
    )
    """,
    "CREATE INDEX idx_tool_usage_tool ON tool_usage (tool_key, ts DESC)",
    "CREATE INDEX idx_tool_usage_task ON tool_usage (task_id, id)",
)

# Separate output schemas and a category make collection adapters discoverable
# and let the execution endpoint validate every normalized result.
TOOL_AGENT_ALIGNMENT_SCHEMA = (
    """
    ALTER TABLE tool_usage DROP CONSTRAINT IF EXISTS tool_usage_agent_key_check
    """,
)


TOOL_USAGE_ALIGNMENT_SCHEMA = (
    """
    ALTER TABLE tool_usage
        DROP CONSTRAINT IF EXISTS tool_usage_task_id_fkey,
        DROP CONSTRAINT IF EXISTS tool_usage_exploration_id_fkey,
        DROP CONSTRAINT IF EXISTS tool_usage_tool_key_fkey,
        DROP CONSTRAINT IF EXISTS tool_usage_intent_id_fkey,
        DROP CONSTRAINT IF EXISTS tool_usage_node_id_fkey
    """,
)


TOOL_COLLECTION_SCHEMA = (
    """
    ALTER TABLE tools
        ADD COLUMN output_schema JSONB NOT NULL DEFAULT '{}'
            CHECK (jsonb_typeof(output_schema) = 'object'),
        ADD COLUMN category TEXT NOT NULL DEFAULT 'offline'
            CHECK (category IN ('offline', 'collection'))
    """,
)
