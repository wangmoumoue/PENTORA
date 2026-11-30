"""Collaboration, LLM records and result-delivery storage (stage 9)."""

COLLABORATION_SCHEMA = (
    """
    CREATE TABLE llm_calls (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT REFERENCES tasks(id) ON DELETE SET NULL,
        purpose TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('success', 'error')),
        latency_ms INTEGER NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
        error TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX llm_calls_task ON llm_calls (task_id, id DESC)",
    """
    CREATE TABLE skills (
        key TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '',
        enabled BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE skill_usage (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        skill_key TEXT NOT NULL REFERENCES skills(key) ON DELETE CASCADE,
        task_id BIGINT REFERENCES tasks(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX skill_usage_task ON skill_usage (task_id, id DESC)",
    """
    CREATE TABLE side_questions (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX side_questions_task ON side_questions (task_id, id DESC)",
    """
    CREATE TABLE asset_enrichment_jobs (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
        tool_key TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'success', 'error')),
        result JSONB,
        error TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX asset_enrichment_task ON asset_enrichment_jobs (task_id, id DESC)",
    """
    CREATE TABLE task_reports (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        format TEXT NOT NULL DEFAULT 'markdown' CHECK (format IN ('markdown')),
        content TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX task_reports_task ON task_reports (task_id, id DESC)",
    """
    CREATE TABLE task_archive_snapshots (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        archive_id BIGINT NOT NULL UNIQUE REFERENCES task_archives(id) ON DELETE CASCADE,
        payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE notifications (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT REFERENCES tasks(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        read_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX notifications_task ON notifications (task_id, id DESC)",
    "CREATE INDEX notifications_unread ON notifications (id DESC) WHERE read_at IS NULL",
    """
    CREATE TABLE mcp_servers (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        url TEXT NOT NULL,
        enabled BOOLEAN NOT NULL DEFAULT true,
        headers JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(headers) = 'object'),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE mcp_tools_cache (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        server_id BIGINT NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        input_schema JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(input_schema) = 'object'),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (server_id, name)
    )
    """,
    "CREATE INDEX mcp_tools_server ON mcp_tools_cache (server_id, name)",
)
