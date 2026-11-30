"""Task archive snapshots for later review."""

import hashlib
import json

from psycopg.types.json import Jsonb

from ..tasks.service import TaskService
from .notifications import NotificationService


class ArchiveService:
    def __init__(self, database):
        self.database = database

    def _snapshot(self, conn, task_id):
        task = TaskService.read_task(conn, task_id)
        environment = conn.execute(
            "SELECT * FROM task_environments WHERE task_id = %s", (task_id,),
        ).fetchone()
        scope = conn.execute(
            "SELECT * FROM task_scope WHERE task_id = %s ORDER BY id", (task_id,),
        ).fetchall()
        exploration = conn.execute(
            "SELECT * FROM explorations WHERE id = %s", (task["exploration_id"],),
        ).fetchone()
        nodes = conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s ORDER BY id",
            (task["exploration_id"],),
        ).fetchall()
        edges = conn.execute(
            "SELECT * FROM exploration_edges WHERE exploration_id = %s ORDER BY src_id, dst_id",
            (task["exploration_id"],),
        ).fetchall()
        anchors = conn.execute(
            """
            SELECT a.* FROM exploration_anchors a
            JOIN exploration_nodes n ON n.id = a.node_id
            WHERE n.exploration_id = %s ORDER BY a.node_id, a.asset_id
            """, (task["exploration_id"],),
        ).fetchall()
        assets = conn.execute(
            """
            SELECT a.* FROM task_asset_links l JOIN asset_api_records a ON a.id = l.asset_id
            WHERE l.task_id = %s ORDER BY a.id
            """, (task_id,),
        ).fetchall()
        findings = conn.execute(
            "SELECT * FROM findings WHERE task_id = %s ORDER BY id", (task_id,),
        ).fetchall()
        evidence = conn.execute(
            "SELECT snapshot_id FROM task_evidence_snapshots WHERE task_id = %s ORDER BY snapshot_id",
            (task_id,),
        ).fetchall()
        return {
            "task": task,
            "environment": environment,
            "scope": scope,
            "exploration": exploration,
            "nodes": nodes,
            "edges": edges,
            "anchors": anchors,
            "assets": assets,
            "findings": findings,
            "evidence_snapshot_ids": [row["snapshot_id"] for row in evidence],
        }

    def create(self, task_id):
        with self.database.connect() as conn:
            task = TaskService.read_task(conn, task_id)
            existing = conn.execute(
                "SELECT * FROM task_archives WHERE task_id = %s", (task_id,),
            ).fetchone()
            if existing is not None:
                snapshot = conn.execute(
                    "SELECT * FROM task_archive_snapshots WHERE archive_id = %s",
                    (existing["id"],),
                ).fetchone()
                return {"archive": existing, "snapshot": snapshot["payload"] if snapshot else None}
            payload = self._snapshot(conn, task_id)
            encoded = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            payload = json.loads(encoded)
            archive = conn.execute(
                """
                INSERT INTO task_archives (
                    task_id, state, phase, progress, format_version, archive_path,
                    sha256, original_size, compressed_size, task_name, task_description,
                    task_goal, original_status, category_id_snapshot, category_name_snapshot,
                    source_task_ids, remaining_timeout_seconds, data_counts,
                    aggregate_stats, archived_at
                ) VALUES (
                    %s, 'ready', 'ready', 100, 2, '', %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, '{}', %s, %s, %s, now()
                ) RETURNING *
                """, (
                    task_id, hashlib.sha256(encoded).hexdigest(), len(encoded), len(encoded),
                    task["name"], task["description"], task["goal"], task["status"],
                    task["category_id"], "", max(0, task["timeout_seconds"]),
                    Jsonb({
                        "nodes": len(payload["nodes"]),
                        "edges": len(payload["edges"]),
                        "assets": len(payload["assets"]),
                        "findings": len(payload["findings"]),
                    }),
                    Jsonb({}),
                ),
            ).fetchone()
            conn.execute(
                "INSERT INTO task_archive_snapshots (archive_id, payload) VALUES (%s, %s)",
                (archive["id"], Jsonb(payload)),
            )
        NotificationService(self.database).create(
            task_id, "archive", f"任务 {task_id} 已归档", f"archive_id={archive['id']}",
        )
        return {"archive": archive, "snapshot": payload}

    def get(self, task_id):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            archive = conn.execute(
                "SELECT * FROM task_archives WHERE task_id = %s", (task_id,),
            ).fetchone()
            if archive is None:
                raise LookupError("archive not found")
            snapshot = conn.execute(
                "SELECT payload FROM task_archive_snapshots WHERE archive_id = %s",
                (archive["id"],),
            ).fetchone()
            return {"archive": archive, "snapshot": snapshot["payload"] if snapshot else None}

    def list(self, after_id=0, limit=50):
        with self.database.connect() as conn:
            return conn.execute(
                "SELECT * FROM task_archives WHERE id > %s ORDER BY id LIMIT %s",
                (after_id, limit),
            ).fetchall()
