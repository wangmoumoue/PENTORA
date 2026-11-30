"""Finding lifecycle, evidence bindings and retests."""

from psycopg.types.json import Jsonb

from ..tasks.service import TaskService
from .models import FindingEvidenceWrite, FindingRetestWrite, FindingUpdate, FindingWrite

FINDING_COLUMNS = (
    "id", "task_id", "node_id", "vulnclass", "name", "severity", "summary",
    "evidence", "worker", "asset_ids", "status", "confidence", "trigger",
    "verification_status", "verification_note", "report", "created_at", "updated_at",
)


def create_finding_node(conn, exploration_id, *, name, summary, vulnclass, severity,
                        status, confidence, trigger):
    payload = {
        "summary": name,
        "detail": summary,
        "vulnclass": vulnclass,
        "severity": severity,
        "status": status,
        "confidence": confidence,
        "trigger": trigger,
    }
    return conn.execute(
        """
        INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
        VALUES (%s, 'finding', 'candidate', 'manual', %s) RETURNING *
        """, (exploration_id, Jsonb(payload)),
    ).fetchone()


def node_state_for(status, verification):
    if verification == "false_positive" or status in ("false_positive", "ignored", "duplicate"):
        return "dismissed"
    if status in ("confirmed", "resolved", "fixed") or verification == "verified":
        return "confirmed"
    if status in ("pending",):
        return "candidate"
    return "unconfirmed"


class FindingService:
    def __init__(self, database):
        self.database = database

    def _finding(self, conn, task_id, finding_id):
        row = conn.execute(
            "SELECT * FROM findings WHERE task_id = %s AND id = %s",
            (task_id, finding_id),
        ).fetchone()
        if row is None:
            raise LookupError("finding not found")
        return row

    def _assets(self, conn, asset_ids):
        if not asset_ids:
            return []
        rows = conn.execute(
            "SELECT id FROM assets WHERE id = ANY(%s::bigint[]) ORDER BY id",
            (asset_ids,),
        ).fetchall()
        found = {row["id"] for row in rows}
        missing = [asset_id for asset_id in asset_ids if asset_id not in found]
        if missing:
            raise ValueError(f"asset ids do not exist: {missing}")
        return sorted(found)

    def create(self, task_id, body: FindingWrite):
        asset_ids = self._assets_for(task_id, body.asset_ids)
        with self.database.connect() as conn:
            task = TaskService.read_task(conn, task_id)
            node = create_finding_node(
                conn, task["exploration_id"],
                name=body.name, summary=body.summary, vulnclass=body.vulnclass,
                severity=body.severity, status="unconfirmed",
                confidence=body.confidence, trigger=body.trigger,
            )
            for asset_id in asset_ids:
                conn.execute(
                    "INSERT INTO exploration_anchors (node_id, asset_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (node["id"], asset_id),
                )
            finding = conn.execute(
                """
                INSERT INTO findings (
                    task_id, node_id, vulnclass, name, severity, summary, evidence,
                    worker, asset_ids, status, confidence, trigger, verification_status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'manual', %s, 'unconfirmed', %s, %s, 'unverified')
                RETURNING *
                """, (
                    task_id, node["id"], body.vulnclass, body.name, body.severity,
                    body.summary, body.evidence, Jsonb(asset_ids), body.confidence, body.trigger,
                ),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO activity (
                    exploration_id, node_id, kind, summary, detail, metadata
                ) VALUES (%s, %s, 'finding_candidate', %s, %s, %s)
                """, (
                    task["exploration_id"], node["id"], body.name, body.summary,
                    Jsonb({"finding_id": finding["id"], "confidence": finding["confidence"]}),
                ),
            )
            return finding

    def _assets_for(self, task_id, asset_ids):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            return self._assets(conn, asset_ids)

    def list(self, task_id, after_id=0, limit=50, status=None, verification_status=None):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            query = "SELECT * FROM findings WHERE task_id = %s AND id > %s"
            params = [task_id, after_id]
            if status is not None:
                query += " AND status = %s"
                params.append(status)
            if verification_status is not None:
                query += " AND verification_status = %s"
                params.append(verification_status)
            return conn.execute(query + " ORDER BY id LIMIT %s", [*params, limit]).fetchall()

    def get(self, task_id, finding_id):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            return self._finding(conn, task_id, finding_id)

    def update(self, task_id, finding_id, body: FindingUpdate):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            current = self._finding(conn, task_id, finding_id)
            fields = body.model_fields_set
            update = {}
            for column in (
                "vulnclass", "name", "severity", "summary", "evidence", "trigger",
                "confidence", "report", "status", "verification_status", "verification_note",
            ):
                if column in fields:
                    update[column] = getattr(body, column)
            status = update.get("status", current["status"])
            verification = update.get("verification_status", current["verification_status"])
            if "status" in fields and "verification_status" not in fields:
                if status == "confirmed":
                    verification = "verified"
                elif status == "false_positive":
                    verification = "false_positive"
                elif status in ("unconfirmed", "pending", "in_progress"):
                    verification = "inconclusive" if status == "in_progress" else "unverified"
            if verification == "verified" and status not in ("confirmed", "resolved", "fixed"):
                status = "confirmed"
                update["status"] = status
            if verification == "false_positive" and status != "false_positive":
                status = "false_positive"
                update["status"] = status
            update["verification_status"] = verification
            assignments = ", ".join(f"{column} = %s" for column in update)
            finding = conn.execute(
                f"UPDATE findings SET {assignments}, updated_at = now() WHERE id = %s RETURNING *",
                [*update.values(), finding_id],
            ).fetchone()
            if current["node_id"] is not None:
                conn.execute(
                    "UPDATE exploration_nodes SET state = %s WHERE id = %s",
                    (node_state_for(status, verification), current["node_id"]),
                )
            conn.execute(
                """
                INSERT INTO activity (exploration_id, node_id, kind, summary, detail, metadata)
                SELECT e.id, %s, 'finding_updated', %s, %s, %s
                FROM explorations e JOIN tasks t ON t.exploration_id = e.id
                WHERE t.id = %s
                """, (
                    current["node_id"], finding["name"], finding["verification_note"],
                    Jsonb({"finding_id": finding_id, "status": finding["status"]}),
                    task_id,
                ),
            )
            return finding

    def verify(self, task_id, finding_id, decision, reason):
        status = "confirmed" if decision == "confirmed" else (
            "false_positive" if decision == "false_positive" else "unconfirmed"
        )
        verification = "verified" if decision == "confirmed" else (
            "false_positive" if decision == "false_positive" else "inconclusive"
        )
        finding = self.update(task_id, finding_id, FindingUpdate(
            status=status, verification_status=verification, verification_note=reason,
        ))
        try:
            from ..collaboration.notifications import NotificationService
            NotificationService(self.database).create(
                task_id, "finding", f"Finding {finding_id} 状态更新",
                f"status={status} verification={verification}",
            )
        except Exception:
            pass
        return finding

    def bind_evidence(self, task_id, finding_id, body: FindingEvidenceWrite):
        with self.database.connect() as conn:
            task = TaskService.read_task(conn, task_id)
            finding = self._finding(conn, task_id, finding_id)
            snapshot = conn.execute(
                "SELECT 1 FROM task_evidence_snapshots WHERE task_id = %s AND snapshot_id = %s",
                (task_id, body.snapshot_id),
            ).fetchone()
            if snapshot is None:
                raise LookupError("evidence not found for this task")
            position = body.position
            if position is None:
                position = conn.execute(
                    "SELECT COALESCE(max(position) + 1, 0) AS position FROM finding_traffic_bindings WHERE finding_id = %s",
                    (finding_id,),
                ).fetchone()["position"]
            binding = conn.execute(
                """
                INSERT INTO finding_traffic_bindings (finding_id, snapshot_id, role, note, position)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (finding_id, snapshot_id) DO UPDATE SET
                    role = EXCLUDED.role, note = EXCLUDED.note, position = EXCLUDED.position
                RETURNING *
                """, (finding_id, body.snapshot_id, body.role, body.note, position),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO activity (exploration_id, node_id, kind, summary, metadata)
                VALUES (%s, %s, 'finding_evidence', %s, %s)
                """, (
                    task["exploration_id"], finding["node_id"], "Evidence bound to finding",
                    Jsonb({"finding_id": finding_id, "snapshot_id": body.snapshot_id}),
                ),
            )
            return binding

    def list_evidence(self, task_id, finding_id, after_id=0, limit=50):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            self._finding(conn, task_id, finding_id)
            return conn.execute(
                """
                SELECT b.*, s.url, s.method, s.status, s.captured_at
                FROM finding_traffic_bindings b
                JOIN traffic_evidence_snapshots s ON s.id = b.snapshot_id
                WHERE b.finding_id = %s AND b.id > %s
                ORDER BY b.position, b.id LIMIT %s
                """, (finding_id, after_id, limit),
            ).fetchall()

    def list_retests(self, task_id, finding_id, after_id=0, limit=50):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            self._finding(conn, task_id, finding_id)
            return conn.execute(
                "SELECT * FROM finding_retests WHERE finding_id = %s AND id > %s ORDER BY id LIMIT %s",
                (finding_id, after_id, limit),
            ).fetchall()

    def create_retest(self, task_id, finding_id, body: FindingRetestWrite):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            self._finding(conn, task_id, finding_id)
            return conn.execute(
                """
                INSERT INTO finding_retests (
                    finding_id, status, verdict, notes, summary, evidence, error,
                    started_at, finished_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now()) RETURNING *
                """, (
                    finding_id, body.status, body.verdict, body.notes,
                    body.summary, body.evidence, body.error,
                ),
            ).fetchone()
