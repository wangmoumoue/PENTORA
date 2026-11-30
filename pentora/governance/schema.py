"""Audit history for manual review of registered task assets."""

TARGET_APPROVAL_SCHEMA = (
    """
    CREATE TABLE task_target_approvals (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
        decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
        reason TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX task_target_approvals_history
    ON task_target_approvals (task_id, asset_id, id)
    """,
    "CREATE INDEX task_target_approvals_asset ON task_target_approvals (asset_id)",
)
