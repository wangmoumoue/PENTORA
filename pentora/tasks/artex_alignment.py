"""Align task/exploration ownership and task columns with ARTEX."""

TASK_EXPLORATION_ALIGNMENT_SCHEMA = (
    """
    ALTER TABLE tasks ADD COLUMN exploration_id BIGINT
    """,
    """
    INSERT INTO explorations (description, goal, created_at, updated_at)
    SELECT t.description, t.goal, t.created_at, t.updated_at FROM tasks t
    WHERE NOT EXISTS (SELECT 1 FROM explorations e WHERE e.task_id = t.id)
    """,
    """
    UPDATE tasks t SET exploration_id = e.id
    FROM explorations e WHERE e.task_id = t.id AND t.exploration_id IS NULL
    """,
    """
    ALTER TABLE tasks ALTER COLUMN exploration_id SET NOT NULL
    """,
    """
    ALTER TABLE tasks ADD CONSTRAINT tasks_exploration_id_key UNIQUE (exploration_id)
    """,
    """
    ALTER TABLE tasks ADD CONSTRAINT tasks_exploration_id_fkey
        FOREIGN KEY (exploration_id) REFERENCES explorations(id) ON DELETE RESTRICT
    """,
    """
    ALTER TABLE tasks
        ADD COLUMN queued BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN queued_at TIMESTAMPTZ,
        ADD COLUMN queue_mode TEXT NOT NULL DEFAULT '',
        ADD COLUMN llm_profile_id BIGINT,
        ADD COLUMN active_llm_profile_id BIGINT,
        ADD COLUMN llm_chain_revision BIGINT NOT NULL DEFAULT 0,
        ADD COLUMN llm_rotate BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN plan_heartbeat_seconds INTEGER NOT NULL DEFAULT 300,
        ADD COLUMN plan_quiet_mode BOOLEAN NOT NULL DEFAULT true,
        ADD COLUMN target_gate BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN end_reason TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE tasks ALTER COLUMN created_at SET DEFAULT now(),
        ALTER COLUMN updated_at SET DEFAULT now(),
        ALTER COLUMN name SET DEFAULT '',
        ALTER COLUMN status SET DEFAULT 'created'
    """,
    """
    ALTER TABLE tasks DROP CONSTRAINT tasks_status_check
    """,
    """
    ALTER TABLE tasks ADD CONSTRAINT tasks_status_check CHECK (
        status IN ('created', 'running', 'paused', 'done', 'failed', 'timeout', 'stopped')
    )
    """,
    """
    ALTER TABLE tasks DROP COLUMN paused
    """,
    """
    ALTER TABLE tasks ADD COLUMN paused BOOLEAN NOT NULL DEFAULT false
    """,
    """
    UPDATE tasks SET paused = (status = 'paused')
    """,
    """
    INSERT INTO exploration_nodes (exploration_id, kind, payload, priority, state, origin)
    SELECT e.id, 'fact',
        jsonb_build_object(
            'summary', 'Task origin: ' || COALESCE(e.description, '') || '; Goal: ' || e.goal,
            'description', e.description,
            'goal', e.goal
        ), 0, 'origin', 'system'
    FROM explorations e
    WHERE NOT EXISTS (
        SELECT 1 FROM exploration_nodes n
        WHERE n.exploration_id = e.id AND n.kind = 'fact' AND n.state = 'origin'
    )
    """,
    """
    ALTER TABLE task_templates ALTER COLUMN intercept_rules DROP EXPRESSION
    """,
    """
    ALTER TABLE task_templates ALTER COLUMN intercept_rules SET DEFAULT '[]',
        ALTER COLUMN intercept_rules SET NOT NULL
    """,
    """
    ALTER TABLE explorations ADD COLUMN round_no BIGINT NOT NULL DEFAULT 0
    """,
    """
    DROP TRIGGER IF EXISTS tasks_create_exploration ON tasks
    """,
    """
    DROP FUNCTION IF EXISTS create_manual_exploration()
    """,
    """
    CREATE OR REPLACE FUNCTION validate_task_asset_source_node() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.source_node_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM exploration_nodes n
            JOIN tasks t ON t.exploration_id = n.exploration_id
            WHERE n.id = NEW.source_node_id AND t.id = NEW.task_id
        ) THEN
            RAISE EXCEPTION 'source node must belong to the task linked to the asset'
                USING ERRCODE = 'foreign_key_violation',
                      CONSTRAINT = 'task_asset_source_node_same_task';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE OR REPLACE FUNCTION validate_node_evidence_task() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM exploration_nodes n
            JOIN tasks t ON t.exploration_id = n.exploration_id
            WHERE n.id = NEW.node_id AND t.id = NEW.task_id
        ) THEN
            RAISE EXCEPTION 'evidence node must belong to the evidence task'
                USING ERRCODE = 'foreign_key_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    """
    DROP TRIGGER IF EXISTS exploration_task_immutable ON explorations
    """,
    """
    ALTER TABLE explorations DROP COLUMN task_id
    """,
    """
    CREATE INDEX idx_tasks_alive ON tasks (created_at DESC) WHERE deleted_at IS NULL
    """,
    """
    CREATE INDEX idx_tasks_status ON tasks (status) WHERE deleted_at IS NULL
    """,
    """
    CREATE INDEX idx_tasks_category ON tasks (category_id, created_at DESC)
    WHERE deleted_at IS NULL AND category_id IS NOT NULL
    """,
    """
    CREATE INDEX idx_tasks_pinned ON tasks (pinned_at DESC)
    WHERE deleted_at IS NULL AND pinned_at IS NOT NULL
    """,
    """
    CREATE INDEX idx_tasks_archived ON tasks (archived_at DESC)
    WHERE archived_at IS NOT NULL
    """,
)
