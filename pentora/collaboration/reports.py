"""Markdown report generation from task, asset, exploration and evidence data."""

from .notifications import NotificationService
from ..tasks.service import TaskService


class ReportService:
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
            """
            SELECT s.id, s.url, s.method, s.status, s.captured_at
            FROM task_evidence_snapshots e JOIN traffic_evidence_snapshots s ON s.id = e.snapshot_id
            WHERE e.task_id = %s ORDER BY s.id
            """, (task_id,),
        ).fetchall()
        activity = conn.execute(
            """
            SELECT a.* FROM activity a JOIN explorations e ON e.id = a.exploration_id
            JOIN tasks t ON t.exploration_id = e.id WHERE t.id = %s
            ORDER BY a.id DESC LIMIT 100
            """, (task_id,),
        ).fetchall()
        usage = conn.execute(
            "SELECT * FROM tool_usage WHERE task_id = %s ORDER BY id", (task_id,),
        ).fetchall()
        intents = conn.execute(
            """
            SELECT n.* FROM exploration_nodes n JOIN explorations e ON e.id = n.exploration_id
            JOIN tasks t ON t.exploration_id = e.id
            WHERE t.id = %s AND n.kind = 'intent' ORDER BY n.id
            """, (task_id,),
        ).fetchall()
        return task, environment, scope, assets, findings, evidence, activity, usage, intents

    def create(self, task_id):
        with self.database.connect() as conn:
            (task, environment, scope, assets, findings, evidence,
             activity, usage, intents) = self._snapshot(conn, task_id)
            lines = [
                f"# PENTORA 任务报告：{task['name'] or task['id']}",
                "",
                f"- 任务 ID：{task['id']}",
                f"- 目标：{task['goal']}",
                f"- 状态：{task['status']}",
                f"- 环境：{environment['environment'] if environment else ''}",
                "",
                "## 授权范围",
            ]
            for rule in scope:
                lines.append(
                    f"- {rule['kind']}：{rule.get('raw') or rule.get('domain') or rule.get('net') or rule.get('url') or rule.get('value')}"
                )
            lines += ["", "## 资产"]
            for asset in assets:
                lines.append(
                    f"- [{asset['type']}] {asset.get('identifier') or asset.get('domain') or asset.get('url') or asset['id']}"
                )
            lines += ["", "## 发现项"]
            for finding in findings:
                lines.append(
                    f"- #{finding['id']} [{finding['severity'] or '-'}] {finding['name']} "
                    f"({finding['status']}/{finding['verification_status']}, "
                    f"confidence={finding['confidence']})"
                )
                if finding["summary"]:
                    lines.append(f"  - {finding['summary']}")
                if finding["evidence"]:
                    lines.append(f"  - 证据：{finding['evidence']}")
            lines += ["", "## 证据"]
            for item in evidence:
                lines.append(f"- {item['id']} {item['method']} {item['url']} status={item['status']}")
            lines += ["", "## Intent"]
            for intent in intents:
                payload = intent["payload"] or {}
                lines.append(
                    f"- #{intent['id']} state={intent['state']} {payload.get('summary', '')} "
                    f"tool={payload.get('tool_key', '')}"
                )
            lines += ["", "## 工具调用"]
            for item in usage:
                lines.append(
                    f"- #{item['id']} {item['tool_key']} status={item['status']} "
                    f"duration={item['duration_ms']}ms agent={item['agent_key'] or '-'}"
                )
            lines += ["", "## 最近活动"]
            for item in reversed(activity):
                lines.append(f"- #{item['id']} [{item['kind']}] {item['summary']}")
            content = "\n".join(lines) + "\n"
            report = conn.execute(
                "INSERT INTO task_reports (task_id, format, content) VALUES (%s, 'markdown', %s) RETURNING *",
                (task_id, content),
            ).fetchone()
        NotificationService(self.database).create(
            task_id, "report", f"任务 {task_id} 报告已生成", f"report_id={report['id']}",
        )
        return report

    def list(self, task_id, after_id=0, limit=20):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            return conn.execute(
                "SELECT id, task_id, format, created_at FROM task_reports WHERE task_id = %s AND id > %s ORDER BY id DESC LIMIT %s",
                (task_id, after_id, limit),
            ).fetchall()

    def get(self, task_id, report_id):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            row = conn.execute(
                "SELECT * FROM task_reports WHERE task_id = %s AND id = %s", (task_id, report_id),
            ).fetchone()
            if row is None:
                raise LookupError("report not found")
            return row
