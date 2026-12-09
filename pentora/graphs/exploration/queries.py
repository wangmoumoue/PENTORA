"""Shared SQL for read-side graph isolation."""

LOCAL_EDGES = """
    FROM exploration_edges e
    JOIN exploration_nodes src ON src.id = e.src_id AND src.exploration_id = e.exploration_id
    JOIN exploration_nodes dst ON dst.id = e.dst_id AND dst.exploration_id = e.exploration_id
    WHERE e.exploration_id = %s
"""
