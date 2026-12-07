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


AGENT_RUNTIME_SCHEMA = (
    """
    ALTER TABLE agent_runs
        ADD COLUMN IF NOT EXISTS lease_owner TEXT,
        ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS checkpoint JSONB NOT NULL DEFAULT '{}'::jsonb,
        ADD COLUMN IF NOT EXISTS cancel_reason TEXT
    """,
    """
    ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_state_check
    """,
    """
    ALTER TABLE agent_runs ADD CONSTRAINT agent_runs_state_check CHECK (
        state IN ('queued', 'running', 'paused', 'stopped', 'done', 'failed', 'interrupted')
    )
    """,
    """
    ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_max_rounds_check
    """,
    """
    ALTER TABLE agent_runs ADD CONSTRAINT agent_runs_max_rounds_check CHECK (
        max_rounds BETWEEN 1 AND 1000
    )
    """,
    "ALTER TABLE agent_runs ALTER COLUMN max_rounds SET DEFAULT 100",
    """
    CREATE INDEX IF NOT EXISTS agent_runs_live
    ON agent_runs (task_id) WHERE state IN ('queued', 'running')
    """,
)
