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
