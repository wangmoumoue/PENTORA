"""Retester: controlled re-check of an existing finding."""

import logging

from psycopg.types.json import Jsonb

from ..collaboration.notifications import NotificationService
from ..tasks.service import TaskService
from ..tools.executor import ToolError, ToolExecutor

logger = logging.getLogger(__name__)

CASE_BY_VULNCLASS = {
    "security_misconfiguration": "security_headers",
    "information_disclosure": "directory_listing",
    "debug_exposure": "debug_page",
}


class Retester:
    def __init__(self, database, executor=None):
        self.database = database
        self.executor = executor or ToolExecutor(database)

    def _target_url(self, conn, finding):
        evidence = conn.execute(
            """
            SELECT s.url FROM finding_traffic_bindings b
            JOIN traffic_evidence_snapshots s ON s.id = b.snapshot_id
            WHERE b.finding_id = %s ORDER BY b.position, b.id LIMIT 1
            """, (finding["id"],),
        ).fetchone()
        if evidence and evidence["url"]:
            return evidence["url"]
        asset_ids = finding["asset_ids"] or []
        if asset_ids:
            asset = conn.execute(
                "SELECT url FROM assets WHERE id = ANY(%s::bigint[]) AND url IS NOT NULL LIMIT 1",
                (asset_ids,),
            ).fetchone()
            if asset:
                return asset["url"]
        raise ValueError("finding has no URL evidence or URL asset to re-check")

    def run(self, task_id, finding_id):
        with self.database.connect() as conn:
            task = TaskService.read_task(conn, task_id)
            if task["status"] != "running":
                raise ValueError("task must be running for a retest")
            finding = conn.execute(
                "SELECT * FROM findings WHERE task_id = %s AND id = %s",
                (task_id, finding_id),
            ).fetchone()
            if finding is None:
                raise LookupError("finding not found")
            url = self._target_url(conn, finding)
        case = CASE_BY_VULNCLASS.get(finding["vulnclass"], "security_headers")
        try:
            result = self.executor.run(
                task_id, "lab_vulnerability_case", {"url": url, "case": case},
                actor="retester", require_running=True,
            )
        except ToolError as exc:
            with self.database.connect() as conn:
                row = conn.execute(
                    """
                    INSERT INTO finding_retests (
                        finding_id, status, verdict, notes, snapshot, summary, evidence, error,
                        started_at, finished_at
                    ) VALUES (%s, 'failed', 'inconclusive', %s, '{}', %s, '', %s, now(), now())
                    RETURNING *
                    """, (finding_id, str(exc)[:1000], "受控复测执行失败", str(exc)[:4000]),
                ).fetchone()
            NotificationService(self.database).create(
                task_id, "retest_failed", f"Finding {finding_id} 复测失败", str(exc)[:1000],
            )
            return row
        detected = bool(result["result"].get("detected"))
        verdict = "reproduced" if detected else "fixed"
        evidence = result["result"].get("evidence") or ""
        with self.database.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO finding_retests (
                    finding_id, status, verdict, notes, snapshot, summary, evidence,
                    started_at, finished_at
                ) VALUES (%s, 'completed', %s, %s, %s, %s, %s, now(), now())
                RETURNING *
                """, (
                    finding_id, verdict, "由 Retester 在授权靶场自动复测",
                    Jsonb(result["result"]), "复测完成", evidence,
                ),
            ).fetchone()
        NotificationService(self.database).create(
            task_id, "retest", f"Finding {finding_id} 复测完成", f"verdict={verdict}",
        )
        logger.info(
            "finding retest completed",
            extra={"task_id": task_id, "finding_id": finding_id, "verdict": verdict},
        )
        return row
