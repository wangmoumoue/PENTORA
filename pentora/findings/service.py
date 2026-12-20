"""Finding lifecycle, evidence bindings and retests."""

from contextlib import nullcontext
from uuid import uuid4

from psycopg.types.json import Jsonb

from ..tasks.access import require_task
from ..tasks.lifecycle import Conflict
from ..graphs.exploration.service import ExplorationService
from .models import EvidenceWrite, FindingEvidenceWrite, FindingRetestWrite, FindingUpdate, FindingWrite

FINDING_COLUMNS = (
    "id", "task_id", "node_id", "vulnclass", "name", "severity", "summary",
    "evidence", "worker", "asset_ids", "status", "confidence", "trigger",
    "verification_status", "verification_note", "report", "created_at", "updated_at",
)


class FindingService:
    def __init__(self, database, exploration=None):
        self.exploration = exploration or ExplorationService(database)
        self.database = database

    def _finding(self, conn, task_id, finding_id, *, lock=False):
        row = conn.execute(
            "SELECT * FROM findings WHERE task_id = %s AND id = %s" + (" FOR UPDATE" if lock else ""),
            (task_id, finding_id),
        ).fetchone()
        if row is None:
            raise LookupError("finding not found")
        return row

    def create(self, task_id, body: FindingWrite, *, conn=None, synthetic=False):
        asset_ids = sorted(set(body.asset_ids))
        with self.database.connect() if conn is None else nullcontext(conn) as conn:
            require_task(conn, task_id, writable=True)
            finding = conn.execute(
                """
                INSERT INTO findings (
                    task_id, node_id, vulnclass, name, severity, summary, evidence,
                    worker, asset_ids, status, confidence, trigger, verification_status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'unconfirmed', %s, %s, 'unverified')
                RETURNING *
                """, (
                    task_id, None, body.vulnclass, body.name, body.severity,
                    body.summary, body.evidence, "mock" if synthetic else "manual",
                    Jsonb(asset_ids), body.confidence, body.trigger,
                ),
            ).fetchone()
            finding["node_id"] = self.exploration.sync_finding_in(conn, task_id, finding["id"])
            self.exploration.finding_activity_in(conn, task_id, finding["id"], "finding_candidate")
            return finding

    def list(self, task_id, after_id=0, limit=50, status=None, verification_status=None):
        with self.database.connect() as conn:
            require_task(conn, task_id)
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
            require_task(conn, task_id)
            return self._finding(conn, task_id, finding_id)

    def update(self, task_id, finding_id, body: FindingUpdate):
        with self.database.connect() as conn:
            require_task(conn, task_id, writable=True)
            current = self._finding(conn, task_id, finding_id, lock=True)
            fields = body.model_fields_set
            if not fields or any(getattr(body, field) is None for field in fields):
                raise ValueError("non-null changes required")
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
                if status in ("confirmed", "resolved", "fixed"):
                    verification = "verified"
                elif status == "false_positive":
                    verification = "false_positive"
                else:
                    verification = "inconclusive" if status == "in_progress" else "unverified"
            elif "verification_status" in fields and "status" not in fields:
                if verification == "verified":
                    status = "confirmed"
                elif verification == "false_positive":
                    status = "false_positive"
                elif status in ("confirmed", "resolved", "fixed", "false_positive"):
                    status = "unconfirmed"
            if ((status in ("confirmed", "resolved", "fixed")) != (verification == "verified")
                    or (status == "false_positive") != (verification == "false_positive")):
                raise ValueError("inconsistent finding and verification status")
            update.update(status=status, verification_status=verification)
            assignments = ", ".join(f"{column} = %s" for column in update)
            finding = conn.execute(
                f"UPDATE findings SET {assignments}, updated_at = now() WHERE id = %s RETURNING *",
                [*update.values(), finding_id],
            ).fetchone()
            finding["node_id"] = self.exploration.sync_finding_in(conn, task_id, finding_id)
            self.exploration.finding_activity_in(conn, task_id, finding_id, "finding_updated")
            return finding

    def verify(self, task_id, finding_id, decision, reason):
        if decision not in ("confirmed", "false_positive", "inconclusive") or not reason.strip():
            raise ValueError("invalid verification decision or reason")
        status = "confirmed" if decision == "confirmed" else (
            "false_positive" if decision == "false_positive" else "unconfirmed"
        )
        verification = "verified" if decision == "confirmed" else (
            "false_positive" if decision == "false_positive" else "inconclusive"
        )
        return self.update(task_id, finding_id, FindingUpdate(
            status=status, verification_status=verification, verification_note=reason,
        ))

    def import_evidence(self, task_id, body: EvidenceWrite, *, conn=None):
        snapshot_id = uuid4().hex
        with self.database.connect() if conn is None else nullcontext(conn) as conn:
            require_task(conn, task_id, writable=True)
            row = conn.execute(
                """
                INSERT INTO traffic_evidence_snapshots (
                    id, source_traffic_id, captured_at, url, method, status, content_type,
                    req_head, resp_head, req_hash, resp_hash, req_len, resp_len
                ) VALUES (
                    %(id)s, %(source_traffic_id)s, %(captured_at)s, %(url)s, %(method)s, %(status)s,
                    %(content_type)s, %(req_head)s, %(resp_head)s, %(req_hash)s, %(resp_hash)s, %(req_len)s, %(resp_len)s
                ) RETURNING *
                """, {**body.model_dump(), "id": snapshot_id},
            ).fetchone()
            conn.execute(
                "INSERT INTO task_evidence_snapshots (task_id, snapshot_id) VALUES (%s, %s)",
                (task_id, snapshot_id),
            )
        return row

    def bind_evidence(self, task_id, finding_id, body: FindingEvidenceWrite, *, conn=None):
        with self.database.connect() if conn is None else nullcontext(conn) as conn:
            require_task(conn, task_id, writable=True)
            self._finding(conn, task_id, finding_id, lock=True)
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
            self.exploration.finding_activity_in(
                conn, task_id, finding_id, "finding_evidence", binding["snapshot_id"], binding_id=binding["id"],
            )
            return binding

    def list_evidence(self, task_id, finding_id, after_id=0, limit=50):
        with self.database.connect() as conn:
            require_task(conn, task_id)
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
            require_task(conn, task_id)
            self._finding(conn, task_id, finding_id)
            return conn.execute(
                "SELECT * FROM finding_retests WHERE finding_id = %s AND id > %s ORDER BY id LIMIT %s",
                (finding_id, after_id, limit),
            ).fetchall()

    def create_retest(self, task_id, finding_id, body: FindingRetestWrite):
        with self.database.connect() as conn:
            require_task(conn, task_id, writable=True)
            finding = self._finding(conn, task_id, finding_id, lock=True)
            # 冻结录入时的业务背景，不复制认证信息或流量正文。
            snapshot = {field: finding[field] for field in (
                "id", "node_id", "asset_ids", "name", "summary", "severity", "vulnclass",
                "status", "verification_status",
            )}
            row = conn.execute(
                """
                INSERT INTO finding_retests (
                    finding_id, status, verdict, notes, summary, evidence, error,
                    snapshot, started_at, finished_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                          CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END)
                ON CONFLICT (finding_id) WHERE status IN ('pending', 'running')
                DO NOTHING RETURNING *
                """, (
                    finding_id, body.status, body.verdict, body.notes,
                    body.summary, body.evidence, body.error, Jsonb(snapshot),
                    body.status != "pending", body.status not in ("pending", "running"),
                ),
            ).fetchone()
            if row is None:
                raise Conflict("finding already has an active retest")
            return row
