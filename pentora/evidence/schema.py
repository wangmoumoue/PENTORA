"""Imported evidence storage and manual review history."""

EVIDENCE_SCHEMA = (
    """
    CREATE TABLE traffic_evidence_snapshots (
        id TEXT PRIMARY KEY,
        source_traffic_id TEXT NOT NULL,
        captured_at BIGINT NOT NULL,
        url TEXT NOT NULL,
        method TEXT NOT NULL,
        status INTEGER NOT NULL,
        content_type TEXT NOT NULL DEFAULT '',
        req_head TEXT NOT NULL,
        resp_head TEXT NOT NULL,
        req_hash TEXT NOT NULL,
        resp_hash TEXT NOT NULL,
        req_len BIGINT NOT NULL,
        resp_len BIGINT NOT NULL,
        unreferenced_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE task_evidence_snapshots (
        task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        snapshot_id TEXT NOT NULL REFERENCES traffic_evidence_snapshots(id) ON DELETE CASCADE,
        PRIMARY KEY (task_id, snapshot_id)
    )
    """,
    "CREATE UNIQUE INDEX task_evidence_snapshot_owner ON task_evidence_snapshots (snapshot_id)",
)


EVIDENCE_REVIEW_SCHEMA = (
    """
    CREATE TABLE evidence_reviews (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT NOT NULL,
        snapshot_id TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('accepted', 'needs_changes')),
        reason TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        FOREIGN KEY (task_id, snapshot_id)
            REFERENCES task_evidence_snapshots(task_id, snapshot_id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX evidence_reviews_snapshot_history ON evidence_reviews (task_id, snapshot_id, id)",
)
