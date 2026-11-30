"""Idempotent follow-up for installations that already applied migrations 19/20."""

TASK_CONSTRAINT_ALIGNMENT = (
    """
    ALTER TABLE task_constraints ALTER COLUMN origin DROP DEFAULT,
        ALTER COLUMN origin DROP NOT NULL
    """,
)


SCHEMA_FOLLOWUP = (
    """
    DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM pg_attribute
            WHERE attrelid = 'task_templates'::regclass
              AND attname = 'intercept_rules'
              AND attgenerated <> ''
        ) THEN
            ALTER TABLE task_templates ALTER COLUMN intercept_rules DROP EXPRESSION;
        END IF;
    END $$;
    """,
    """
    ALTER TABLE task_templates
        ALTER COLUMN intercept_rules SET DEFAULT '[]',
        ALTER COLUMN intercept_rules SET NOT NULL
    """,
    """
    ALTER TABLE exploration_nodes
        ALTER COLUMN origin DROP DEFAULT,
        ALTER COLUMN origin DROP NOT NULL
    """,
    """
    ALTER TABLE activity
        ALTER COLUMN kind DROP NOT NULL,
        ALTER COLUMN summary DROP NOT NULL,
        ALTER COLUMN detail DROP NOT NULL,
        ALTER COLUMN detail DROP DEFAULT
    """,
    """
    ALTER TABLE task_constraints ALTER COLUMN origin DROP DEFAULT,
        ALTER COLUMN origin DROP NOT NULL
    """,
)
