"""Persistent agent operations on the exploration graph."""

from uuid import uuid4

from psycopg.types.json import Jsonb

INTENT_TERMINAL = {"done", "blocked", "exhausted", "stopped", "deleted"}


class AgentStore:
    def __init__(self, database):
        self.database = database

    def bump_round(self, exploration_id):
        with self.database.connect() as conn:
            row = conn.execute(
                "UPDATE explorations SET round_no = round_no + 1 WHERE id = %s RETURNING round_no",
                (exploration_id,),
            ).fetchone()
            return row["round_no"]

    def log(self, conn, exploration_id, kind, summary, *, node_id=None, detail="", metadata=None):
        return conn.execute(
            """
            INSERT INTO activity (
                exploration_id, node_id, kind, summary, detail, metadata
            ) VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """, (exploration_id, node_id, kind, summary, detail, Jsonb(metadata or {})),
        ).fetchone()

    def create_goal(self, context, summary, detail=""):
        payload = {"summary": summary, "detail": detail}
        with self.database.connect() as conn:
            node = conn.execute(
                """
                INSERT INTO exploration_nodes (
                    exploration_id, kind, state, payload, priority, origin
                ) VALUES (%s, 'goal', 'open', %s, 0, 'planner')
                RETURNING *
                """, (context.exploration_id, Jsonb(payload)),
            ).fetchone()
            if context.origin_fact_id is not None:
                conn.execute(
                    """
                    INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
                    VALUES (%s, %s, 'spawns', %s) ON CONFLICT DO NOTHING
                    """, (context.exploration_id, context.origin_fact_id, node["id"]),
                )
            self.log(conn, context.exploration_id, "goal_created", summary, node_id=node["id"])
            return node

    def create_intent(self, context, draft):
        payload = {
            "summary": draft.summary,
            "detail": draft.detail,
            "tool_key": draft.tool_key,
            "arguments": draft.arguments,
            "depends_on": list(draft.depends_on),
        }
        with self.database.connect() as conn:
            node = conn.execute(
                """
                INSERT INTO exploration_nodes (
                    exploration_id, kind, state, payload, priority, origin
                ) VALUES (%s, 'intent', 'open', %s, %s, 'planner')
                RETURNING *
                """, (context.exploration_id, Jsonb(payload), draft.priority),
            ).fetchone()
            parent = draft.goal_node_id or context.origin_fact_id
            if parent is not None:
                conn.execute(
                    """
                    INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
                    VALUES (%s, %s, 'spawns', %s) ON CONFLICT DO NOTHING
                    """, (context.exploration_id, parent, node["id"]),
                )
            for asset_id in dict.fromkeys(draft.anchor_asset_ids):
                conn.execute(
                    """
                    INSERT INTO exploration_anchors (node_id, asset_id)
                    VALUES (%s, %s) ON CONFLICT DO NOTHING
                    """, (node["id"], asset_id),
                )
            self.log(
                conn, context.exploration_id, "intent_created", draft.summary,
                node_id=node["id"], metadata={"tool_key": draft.tool_key, "arguments": draft.arguments},
            )
            return node

    def claim_next_intent(self, context, owner):
        token = uuid4().hex
        with self.database.connect() as conn:
            node = conn.execute(
                """
                WITH candidate AS (
                    SELECT n.id FROM exploration_nodes n
                    WHERE n.exploration_id = %s AND n.kind = 'intent' AND n.state = 'open'
                      AND NOT EXISTS (
                          SELECT 1
                          FROM jsonb_array_elements_text(
                              COALESCE(n.payload->'depends_on', '[]'::jsonb)
                          ) AS dep(value)
                          JOIN exploration_nodes d
                            ON d.exploration_id = n.exploration_id
                           AND d.id = dep.value::bigint
                          WHERE d.state <> 'done'
                      )
                    ORDER BY n.priority DESC, n.id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE exploration_nodes n
                SET state = 'running', owner = %s, unclaim_token = %s,
                    last_heartbeat_at = now(), content_version = content_version + 1
                FROM candidate
                WHERE n.id = candidate.id
                RETURNING n.*
                """, (context.exploration_id, owner, token),
            ).fetchone()
            if node is None:
                return None, None
            self.log(conn, context.exploration_id, "intent_claimed", f"Claimed by {owner}", node_id=node["id"])
            return node, token

    def claim_intent(self, context, intent_id, owner):
        token = uuid4().hex
        with self.database.connect() as conn:
            node = conn.execute(
                """
                UPDATE exploration_nodes
                SET state = 'running', owner = %s, unclaim_token = %s,
                    last_heartbeat_at = now(), content_version = content_version + 1
                WHERE exploration_id = %s AND id = %s AND kind = 'intent' AND state = 'open'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(
                          COALESCE(exploration_nodes.payload->'depends_on', '[]'::jsonb)
                      ) AS dep(value)
                      JOIN exploration_nodes d
                        ON d.exploration_id = exploration_nodes.exploration_id
                       AND d.id = dep.value::bigint
                      WHERE d.state <> 'done'
                  )
                RETURNING *
                """, (owner, token, context.exploration_id, intent_id),
            ).fetchone()
            if node is None:
                return None, None
            self.log(conn, context.exploration_id, "intent_claimed", f"Claimed by {owner}", node_id=node["id"])
            return node, token

    def settle_intent(self, context, intent_id, token, state, reason=""):
        if state not in INTENT_TERMINAL:
            raise ValueError("intent settlement state must be terminal")
        with self.database.connect() as conn:
            node = conn.execute(
                """
                UPDATE exploration_nodes
                SET state = %s, unclaim_token = NULL, last_heartbeat_at = NULL,
                    completed_at = COALESCE(completed_at, now()),
                    blocked_reason = CASE WHEN %s = 'blocked' THEN %s ELSE blocked_reason END,
                    delete_reason = CASE WHEN %s = 'deleted' THEN %s ELSE delete_reason END,
                    content_version = content_version + 1
                WHERE exploration_id = %s AND id = %s AND kind = 'intent' AND unclaim_token = %s
                RETURNING *
                """, (
                    state, state, reason, state, reason,
                    context.exploration_id, intent_id, token,
                ),
            ).fetchone()
            if node is None:
                return None
            self.log(
                conn, context.exploration_id, "intent_settled", f"Intent {state}",
                node_id=intent_id, detail=reason,
            )
            return node

    def heartbeat_intent(self, intent_id, token):
        with self.database.connect() as conn:
            return conn.execute(
                """
                UPDATE exploration_nodes SET last_heartbeat_at = now()
                WHERE id = %s AND kind = 'intent' AND state = 'running' AND unclaim_token = %s
                RETURNING id
                """, (intent_id, token),
            ).fetchone()

    def release_intent(self, context, intent_id, token, reason=""):
        with self.database.connect() as conn:
            node = conn.execute(
                """
                UPDATE exploration_nodes
                SET state = 'open', owner = NULL, unclaim_token = NULL, last_heartbeat_at = NULL,
                    blocked_reason = NULL, content_version = content_version + 1
                WHERE exploration_id = %s AND id = %s AND kind = 'intent'
                  AND state = 'running' AND unclaim_token = %s
                RETURNING *
                """, (context.exploration_id, intent_id, token),
            ).fetchone()
            if node is not None:
                self.log(conn, context.exploration_id, "intent_released", reason, node_id=intent_id)
            return node

    def reclaim_expired(self, context, ttl_seconds):
        with self.database.connect() as conn:
            rows = conn.execute(
                """
                UPDATE exploration_nodes
                SET state = 'open', owner = NULL, unclaim_token = NULL,
                    last_heartbeat_at = NULL, content_version = content_version + 1
                WHERE exploration_id = %s AND kind = 'intent' AND state = 'running'
                  AND (last_heartbeat_at IS NULL OR last_heartbeat_at < now() - make_interval(secs => %s))
                RETURNING *
                """, (context.exploration_id, ttl_seconds),
            ).fetchall()
            for node in rows:
                self.log(
                    conn, context.exploration_id, "intent_reclaimed",
                    "Claim expired and returned to the frontier", node_id=node["id"],
                )
            return len(rows)

    def emit_event(self, context, kind, payload=None, run_id=None):
        with self.database.connect() as conn:
            return conn.execute(
                """
                INSERT INTO agent_events (task_id, exploration_id, run_id, kind, payload)
                VALUES (%s, %s, %s, %s, %s) RETURNING *
                """, (
                    context.task_id, context.exploration_id, run_id, kind,
                    Jsonb(payload or {}),
                ),
            ).fetchone()

    def start_run(self, task_id, max_workers, max_rounds, lease_owner=None):
        with self.database.connect() as conn:
            return conn.execute(
                """
                INSERT INTO agent_runs (
                    task_id, state, max_workers, max_rounds, lease_owner,
                    heartbeat_at, checkpoint
                ) VALUES (%s, 'running', %s, %s, %s, now(), '{}'::jsonb)
                RETURNING *
                """, (task_id, max_workers, max_rounds, lease_owner),
            ).fetchone()

    def update_run(self, run_id, state=None, round_no=None, error=""):
        with self.database.connect() as conn:
            return conn.execute(
                """
                UPDATE agent_runs SET
                    state = COALESCE(%s, state),
                    round_no = COALESCE(%s, round_no),
                    error = %s,
                    finished_at = CASE WHEN %s IN ('done', 'failed', 'stopped', 'paused', 'interrupted')
                        THEN now() ELSE finished_at END
                WHERE id = %s RETURNING *
                """, (state, round_no, error, state, run_id),
            ).fetchone()

    def save_checkpoint(self, run_id, checkpoint, round_no=None):
        with self.database.connect() as conn:
            return conn.execute(
                """
                UPDATE agent_runs SET
                    checkpoint = %s,
                    round_no = COALESCE(%s, round_no),
                    heartbeat_at = now()
                WHERE id = %s RETURNING *
                """, (Jsonb(checkpoint), round_no, run_id),
            ).fetchone()

    def heartbeat_run(self, run_id):
        with self.database.connect() as conn:
            return conn.execute(
                """
                UPDATE agent_runs SET heartbeat_at = now()
                WHERE id = %s AND state = 'running'
                RETURNING id
                """, (run_id,),
            ).fetchone()

    def finish_run(self, run_id, state, reason=""):
        reason = reason or ""
        error = reason[:4000] if state in ("failed", "interrupted") else ""
        cancel_reason = (
            reason[:1000] if state in ("paused", "stopped", "interrupted") else None
        )
        with self.database.connect() as conn:
            return conn.execute(
                """
                UPDATE agent_runs SET
                    state = %s,
                    error = %s,
                    cancel_reason = %s,
                    heartbeat_at = now(),
                    finished_at = now()
                WHERE id = %s RETURNING *
                """, (state, error, cancel_reason, run_id),
            ).fetchone()

    def mark_exploration(self, context, status):
        with self.database.connect() as conn:
            return conn.execute(
                "UPDATE explorations SET status = %s WHERE id = %s RETURNING *",
                (status, context.exploration_id),
            ).fetchone()

    def counts(self, context):
        open_intents = sum(1 for node in context.intents if node["state"] == "open")
        running = sum(1 for node in context.intents if node["state"] == "running")
        done = sum(1 for node in context.intents if node["state"] == "done")
        return {
            "goals": len(context.goals),
            "facts": len(context.facts),
            "intents": len(context.intents),
            "open_intents": open_intents,
            "running_intents": running,
            "done_intents": done,
            "covered_assets": len(context.covered_asset_ids),
            "task_assets": len(context.assets),
        }
