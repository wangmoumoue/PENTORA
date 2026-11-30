"""Align exploration node kinds, states and claim columns with ARTEX."""

EXPLORATION_NODE_ALIGNMENT_SCHEMA = (
    """
    ALTER TABLE exploration_nodes
        ALTER COLUMN payload SET DEFAULT '{}',
        ALTER COLUMN state SET DEFAULT 'open',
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
    ALTER TABLE exploration_nodes DROP CONSTRAINT exploration_nodes_check
    """,
    """
    ALTER TABLE exploration_nodes ADD CONSTRAINT ck_node_kind
        CHECK (kind IN ('begin', 'goal', 'intent', 'fact', 'finding', 'hint', 'digest'))
    """,
    """
    ALTER TABLE exploration_nodes ADD CONSTRAINT ck_node_state CHECK (
        (kind = 'begin' AND state IN ('open'))
        OR (kind = 'intent' AND state IN (
            'open', 'running', 'paused', 'done', 'blocked', 'exhausted', 'stopped', 'deleted'
        ))
        OR (kind = 'goal' AND state IN ('open', 'met', 'abandoned'))
        OR (kind = 'fact' AND state IN ('confirmed', 'dismissed', 'origin'))
        OR (kind = 'finding' AND state IN ('confirmed', 'dismissed'))
        OR (kind = 'hint' AND state IN ('active', 'consumed'))
        OR (kind = 'digest' AND state IN ('active', 'superseded'))
    )
    """,
    """
    ALTER TABLE exploration_nodes DROP COLUMN cold_since_round,
        DROP COLUMN last_heartbeat_at,
        DROP COLUMN unclaim_token
    """,
    """
    ALTER TABLE exploration_nodes
        ADD COLUMN cold_since_round BIGINT,
        ADD COLUMN last_heartbeat_at TIMESTAMPTZ,
        ADD COLUMN unclaim_token TEXT
    """,
    """
    CREATE INDEX idx_expnodes_part ON exploration_nodes (exploration_id, kind)
    """,
    """
    CREATE INDEX idx_expnodes_frontier ON exploration_nodes (exploration_id, priority DESC)
    WHERE kind = 'intent' AND state = 'open'
    """,
    """
    CREATE INDEX idx_expedges_src ON exploration_edges (src_id, rel)
    """,
    """
    CREATE INDEX idx_expedges_dst ON exploration_edges (dst_id, rel)
    """,
    """
    CREATE INDEX idx_anchor_asset ON exploration_anchors (asset_id)
    """,
    """
    CREATE INDEX idx_act_since ON activity (exploration_id, id)
    """,
    """
    CREATE INDEX idx_act_tool_call ON activity (exploration_id, tool_use_id, id)
    WHERE kind IN ('tool_use', 'tool_result')
    """,
    """
    CREATE INDEX idx_act_worker ON activity (exploration_id, worker, id)
    """,
    """
    CREATE INDEX idx_act_main_seg ON activity (exploration_id, main_seg, id)
    WHERE worker = 'mainagent'
    """,
    """
    CREATE INDEX idx_act_result_usage ON activity (exploration_id)
    INCLUDE (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)
    WHERE kind = 'result'
    """,
    """
    CREATE INDEX idx_act_latest ON activity (exploration_id, created_at DESC)
    """,
)
