"""Tool policy audit and Agent Engine observability tables."""

AGENT_ENGINE_SCHEMA = (
    """
    ALTER TABLE tool_usage DROP CONSTRAINT tool_usage_status_check
    """,
    """
    ALTER TABLE tool_usage ADD CONSTRAINT tool_usage_status_check CHECK (
        status IN ('running', 'success', 'error', 'rejected', 'rate_limited', 'blocked', 'timeout')
    )
    """,
    """
    CREATE INDEX tool_usage_running ON tool_usage (task_id, started_at)
    WHERE status = 'running'
    """,
    """
    CREATE TABLE agent_runs (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK (state IN ('running', 'paused', 'stopped', 'done', 'failed')),
        max_workers INTEGER NOT NULL DEFAULT 2 CHECK (max_workers BETWEEN 1 AND 8),
        max_rounds INTEGER NOT NULL DEFAULT 3 CHECK (max_rounds BETWEEN 1 AND 10),
        round_no BIGINT NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX agent_runs_task ON agent_runs (task_id, id DESC)",
    """
    CREATE TABLE agent_events (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        exploration_id BIGINT REFERENCES explorations(id) ON DELETE CASCADE,
        run_id BIGINT REFERENCES agent_runs(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        payload JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(payload) = 'object'),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX agent_events_task ON agent_events (task_id, id DESC)",
    "CREATE INDEX agent_events_kind ON agent_events (task_id, kind, id DESC)",
)
