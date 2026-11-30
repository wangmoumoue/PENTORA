"""Findings, evidence bindings and controlled retest storage (stage 8)."""

FINDINGS_SCHEMA = (
    """
    ALTER TABLE tools DROP CONSTRAINT tools_category_check
    """,
    """
    ALTER TABLE tools ADD CONSTRAINT tools_category_check
        CHECK (category IN ('offline', 'collection', 'security'))
    """,
    """
    ALTER TABLE exploration_nodes DROP CONSTRAINT ck_node_state
    """,
    """
    ALTER TABLE exploration_nodes ADD CONSTRAINT ck_node_state CHECK (
        (kind = 'begin' AND state IN ('open'))
        OR (kind = 'intent' AND state IN (
            'open', 'running', 'paused', 'done', 'blocked', 'exhausted', 'stopped', 'deleted'
        ))
        OR (kind = 'goal' AND state IN ('open', 'met', 'abandoned'))
        OR (kind = 'fact' AND state IN ('confirmed', 'dismissed', 'origin'))
        OR (kind = 'finding' AND state IN ('candidate', 'unconfirmed', 'confirmed', 'dismissed'))
        OR (kind = 'hint' AND state IN ('active', 'consumed'))
        OR (kind = 'digest' AND state IN ('active', 'superseded'))
    )
    """,
    """
    CREATE TABLE findings (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id BIGINT REFERENCES tasks(id) ON DELETE CASCADE,
        node_id BIGINT REFERENCES exploration_nodes(id) ON DELETE SET NULL,
        vulnclass TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL DEFAULT '',
        severity TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        worker TEXT NOT NULL DEFAULT '',
        asset_ids JSONB NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(asset_ids) = 'array'),
        status TEXT NOT NULL DEFAULT 'unconfirmed' CHECK (status IN (
            'pending', 'in_progress', 'unconfirmed', 'confirmed', 'resolved', 'fixed',
            'false_positive', 'ignored', 'duplicate', 'risk_accepted'
        )),
        confidence INTEGER NOT NULL DEFAULT 0 CHECK (confidence BETWEEN 0 AND 100),
        trigger TEXT NOT NULL DEFAULT '',
        verification_status TEXT NOT NULL DEFAULT 'unverified' CHECK (verification_status IN (
            'unverified', 'verified', 'inconclusive', 'false_positive', 'blocked'
        )),
        verification_note TEXT NOT NULL DEFAULT '',
        report TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX findings_task ON findings (task_id, created_at DESC)",
    "CREATE INDEX findings_status ON findings (status, created_at DESC)",
    "CREATE INDEX findings_asset_ids ON findings USING GIN (asset_ids jsonb_path_ops)",
    "CREATE INDEX findings_node ON findings (node_id)",
    """
    CREATE TABLE finding_traffic_bindings (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        finding_id BIGINT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
        snapshot_id TEXT NOT NULL REFERENCES traffic_evidence_snapshots(id) ON DELETE CASCADE,
        role TEXT NOT NULL DEFAULT 'supporting',
        note TEXT NOT NULL DEFAULT '',
        position INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (finding_id, snapshot_id)
    )
    """,
    "CREATE INDEX finding_traffic_order ON finding_traffic_bindings (finding_id, position, id)",
    "CREATE INDEX finding_traffic_snapshot ON finding_traffic_bindings (snapshot_id)",
    """
    CREATE TABLE finding_retests (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        finding_id BIGINT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
            'pending', 'running', 'completed', 'failed', 'stopped'
        )),
        verdict TEXT NOT NULL DEFAULT '' CHECK (verdict IN ('', 'reproduced', 'fixed', 'inconclusive')),
        notes TEXT NOT NULL DEFAULT '',
        snapshot JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(snapshot) = 'object'),
        summary TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX finding_retests_history ON finding_retests (finding_id, id DESC)",
    """
    CREATE UNIQUE INDEX finding_retests_active ON finding_retests (finding_id)
    WHERE status IN ('pending', 'running')
    """,
)
