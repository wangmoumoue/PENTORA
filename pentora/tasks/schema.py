"""Task catalog and archival tables for manual assessments."""

TASK_MANAGEMENT_SCHEMA = (
    """
    ALTER TABLE tasks
        ADD COLUMN paused BOOLEAN GENERATED ALWAYS AS (status = 'paused') STORED,
        ADD COLUMN parent_ref TEXT,
        ADD COLUMN timeout_seconds INTEGER NOT NULL DEFAULT 0 CHECK (timeout_seconds >= 0),
        ADD COLUMN coverage_enabled BOOLEAN NOT NULL DEFAULT true,
        ADD COLUMN pinned_at TIMESTAMPTZ,
        ADD COLUMN first_run_at TIMESTAMPTZ,
        ADD COLUMN deadline_at TIMESTAMPTZ,
        ADD COLUMN paused_at TIMESTAMPTZ,
        ADD COLUMN archived_at TIMESTAMPTZ,
        ADD COLUMN deleted_at TIMESTAMPTZ,
        ADD COLUMN completed_at TIMESTAMPTZ
    """,
    """
    UPDATE tasks t SET first_run_at = history.started_at,
        paused_at = CASE WHEN t.status = 'paused' THEN history.last_pause_at END,
        completed_at = CASE WHEN t.status = 'stopped' THEN history.stopped_at END
    FROM (
        SELECT task_id, min(created_at) FILTER (WHERE action = 'start') AS started_at,
            max(created_at) FILTER (WHERE action = 'pause') AS last_pause_at,
            max(created_at) FILTER (WHERE action = 'stop') AS stopped_at
        FROM task_activity GROUP BY task_id
    ) history WHERE t.id = history.task_id
    """,
    "CREATE INDEX task_management_category ON tasks (category_id, created_at DESC) WHERE category_id IS NOT NULL",
    """
    CREATE TABLE task_archives (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
        state TEXT NOT NULL DEFAULT 'archive_queued' CHECK (state IN (
            'archive_queued', 'archiving', 'archive_failed', 'ready',
            'restore_queued', 'restoring', 'restore_failed',
            'delete_queued', 'deleting', 'delete_failed'
        )),
        phase TEXT NOT NULL DEFAULT 'queued',
        progress INTEGER NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
        error TEXT NOT NULL DEFAULT '',
        warnings JSONB NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(warnings) = 'array'),
        format_version INTEGER NOT NULL DEFAULT 2,
        archive_path TEXT NOT NULL DEFAULT '',
        sha256 TEXT NOT NULL DEFAULT '',
        original_size BIGINT NOT NULL DEFAULT 0 CHECK (original_size >= 0),
        compressed_size BIGINT NOT NULL DEFAULT 0 CHECK (compressed_size >= 0),
        task_name TEXT NOT NULL DEFAULT '',
        task_description TEXT NOT NULL DEFAULT '',
        task_goal TEXT NOT NULL DEFAULT '',
        original_status TEXT NOT NULL DEFAULT '',
        category_id_snapshot BIGINT,
        category_name_snapshot TEXT NOT NULL DEFAULT '',
        source_task_ids BIGINT[] NOT NULL DEFAULT '{}',
        remaining_timeout_seconds BIGINT NOT NULL DEFAULT 0 CHECK (remaining_timeout_seconds >= 0),
        data_counts JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(data_counts) = 'object'),
        aggregate_stats JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(aggregate_stats) = 'object'),
        archived_at TIMESTAMPTZ,
        requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX task_archives_state ON task_archives (state, requested_at, id)",
    "CREATE INDEX task_archives_archived ON task_archives (archived_at DESC, id DESC)",
    "CREATE INDEX task_archives_sources ON task_archives USING GIN (source_task_ids)",
    """
    CREATE TRIGGER task_archives_updated_at BEFORE UPDATE ON task_archives
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
    """
    CREATE TABLE task_templates (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(btrim(name)) > 0),
        nkey TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL,
        goal TEXT NOT NULL,
        category_id BIGINT REFERENCES task_categories(id) ON DELETE SET NULL,
        intercept_rules JSONB GENERATED ALWAYS AS ('[]'::JSONB) STORED,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX task_templates_updated ON task_templates (updated_at DESC, id DESC)",
    """
    CREATE TRIGGER task_templates_updated_at BEFORE UPDATE ON task_templates
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
    """
    CREATE TABLE task_relations (
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        source_task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (task_id, source_task_id),
        CHECK (task_id <> source_task_id)
    )
    """,
    "CREATE INDEX task_relations_source ON task_relations (source_task_id)",
)

# Task-level execution environment. The identifier is kept separate from the
# free-form configuration object so a task can be reproduced against the same
# lab profile without parsing the task description or scope text.
TASK_ENVIRONMENT_SCHEMA = (
    """
    CREATE TABLE task_environments (
        task_id BIGINT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        environment TEXT NOT NULL CHECK (length(btrim(environment)) > 0),
        config JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(config) = 'object'),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    INSERT INTO task_environments (task_id, environment, config)
    SELECT id, 'lab', '{}' FROM tasks
    """,
    """
    CREATE FUNCTION create_task_environment() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO task_environments (task_id, environment, config)
        VALUES (NEW.id, 'lab', '{}');
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER tasks_create_environment AFTER INSERT ON tasks
    FOR EACH ROW EXECUTE FUNCTION create_task_environment()
    """,
    """
    CREATE TRIGGER task_environments_updated_at BEFORE UPDATE ON task_environments
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
)
