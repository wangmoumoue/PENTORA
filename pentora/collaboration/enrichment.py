"""Asynchronous asset enrichment jobs."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from psycopg.types.json import Jsonb

from ..tasks.service import TaskService
from ..tools.executor import ToolExecutor

logger = logging.getLogger(__name__)
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pentora-enrich")


class EnrichmentService:
    def __init__(self, database):
        self.database = database

    def _arguments(self, conn, task_id, asset_id, tool_key):
        asset = conn.execute(
            """
            SELECT a.* FROM task_asset_links l JOIN asset_api_records a ON a.id = l.asset_id
            WHERE l.task_id = %s AND l.asset_id = %s
            """, (task_id, asset_id),
        ).fetchone()
        if asset is None:
            raise LookupError("asset is not registered to this task")
        if tool_key is None:
            if asset["type"] == "url":
                tool_key = "http_probe"
            elif asset["type"] in ("root_domain", "subdomain"):
                tool_key = "dns_lookup"
            else:
                raise ValueError("tool_key is required for this asset type")
        if tool_key == "dns_lookup":
            host = asset.get("domain") or asset.get("ip")
            if not host:
                raise ValueError("asset has no host")
            return tool_key, {"host": host}
        if tool_key == "http_probe":
            if not asset.get("url"):
                raise ValueError("asset has no url")
            return tool_key, {"url": asset["url"]}
        if tool_key == "web_security_headers":
            if not asset.get("url"):
                raise ValueError("asset has no url")
            return tool_key, {"url": asset["url"]}
        if tool_key == "service_baseline":
            host = asset.get("ip") or asset.get("domain")
            if not host:
                raise ValueError("asset has no host")
            return tool_key, {"host": host, "port": asset.get("port") or 80}
        raise ValueError("unsupported enrichment tool")

    def enqueue(self, task_id, asset_id, tool_key=None):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            tool_key, arguments = self._arguments(conn, task_id, asset_id, tool_key)
            job = conn.execute(
                """
                INSERT INTO asset_enrichment_jobs (task_id, asset_id, tool_key, status)
                VALUES (%s, %s, %s, 'queued') RETURNING *
                """, (task_id, asset_id, tool_key),
            ).fetchone()
        _EXECUTOR.submit(self._run, job["id"], task_id, tool_key, arguments)
        return job

    def _run(self, job_id, task_id, tool_key, arguments):
        try:
            with self.database.connect() as conn:
                conn.execute(
                    "UPDATE asset_enrichment_jobs SET status = 'running', updated_at = now() WHERE id = %s",
                    (job_id,),
                )
            result = ToolExecutor(self.database).run(
                task_id, tool_key, arguments, actor="enrichment",
            )
            with self.database.connect() as conn:
                conn.execute(
                    """
                    UPDATE asset_enrichment_jobs SET status = 'success', result = %s,
                        error = '', updated_at = now() WHERE id = %s
                    """, (Jsonb(result), job_id),
                )
        except Exception as exc:
            logger.exception("asset enrichment failed", extra={"task_id": task_id, "job_id": job_id})
            try:
                with self.database.connect() as conn:
                    conn.execute(
                        "UPDATE asset_enrichment_jobs SET status = 'error', error = %s, updated_at = now() WHERE id = %s",
                        (str(exc)[:4000], job_id),
                    )
            except Exception:
                logger.exception("failed to update enrichment job", extra={"job_id": job_id})

    def list(self, task_id, after_id=0, limit=50):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            return conn.execute(
                "SELECT * FROM asset_enrichment_jobs WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
                (task_id, after_id, limit),
            ).fetchall()
