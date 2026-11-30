"""Add the ARTEX task updated_at trigger."""

TASK_TRIGGER_ALIGNMENT_SCHEMA = (
    """
    CREATE OR REPLACE FUNCTION catalog_set_updated_at() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        NEW.updated_at = now();
        RETURN NEW;
    END;
    $$
    """,
    """
    DROP TRIGGER IF EXISTS tasks_updated_at ON tasks
    """,
    """
    CREATE TRIGGER tasks_updated_at BEFORE UPDATE ON tasks
    FOR EACH ROW EXECUTE FUNCTION catalog_set_updated_at()
    """,
)
