"""PostgreSQL task records. The service owns each transaction boundary."""

from psycopg.types.json import Jsonb

from ..governance.access import load_scope_rules
from ..graphs.asset.scope import add_operator_task_scope, task_scope_record
from .lifecycle import Conflict, InvalidConfiguration, TaskNotFound
from .models import Task, TaskStatus as S

# Keep the existing CHECK constraints. The latest run distinguishes a manual
# stop from a completed task, even if the operator chose an arbitrary reason.
SELECT_TASK = """
    SELECT t.*, r.id AS run_id,
        CASE WHEN t.status='done' AND r.state IN ('stopped','interrupted') THEN 'stopped'
             WHEN t.status='done' THEN 'completed'
             WHEN t.status='paused' AND t.end_reason='interrupted' THEN 'interrupted'
             ELSE t.status END AS logical_status
    FROM tasks t LEFT JOIN LATERAL (
        SELECT id,state FROM agent_runs WHERE task_id=t.id ORDER BY id DESC LIMIT 1
    ) r ON true WHERE t.deleted_at IS NULL
"""
DB_STATUS = {S.STOPPED: "done", S.COMPLETED: "done", S.INTERRUPTED: "paused"}
RUN_STATUS = {S.TIMEOUT: "stopped", S.COMPLETED: "done"}


def entity(row):
    return Task.model_validate({**row, "status": row["logical_status"]})


def require_task(conn, task_id):
    """Check ownership context on the caller's existing transaction."""
    row = conn.execute(
        "SELECT id, exploration_id FROM tasks WHERE id=%s AND deleted_at IS NULL", (task_id,),
    ).fetchone()
    if not row:
        raise TaskNotFound(f"task {task_id} not found")
    return row


class TaskRepository:
    def __init__(self, database):
        self.transaction = database.connect

    def get(self, conn, task_id, *, lock=False):
        statement = SELECT_TASK + " AND t.id=%s" + (" FOR UPDATE OF t" if lock else "")
        row = conn.execute(statement, (task_id,)).fetchone()
        if not row:
            raise TaskNotFound(f"task {task_id} not found")
        return entity(row)

    def list(self, conn, after_id, limit, status):
        rows = conn.execute(
            "SELECT * FROM (" + SELECT_TASK + """) q WHERE id > %s
            AND (%s::text IS NULL OR logical_status=%s) ORDER BY id LIMIT %s""",
            (after_id, status, status, limit),
        )
        return [entity(row) for row in rows]

    def validate_profile(self, conn, profile_id):
        if profile_id is not None and not conn.execute(
            "SELECT id FROM llm_profiles WHERE id=%s FOR KEY SHARE", (profile_id,),
        ).fetchone():
            raise InvalidConfiguration("unknown model profile")

    def create(self, conn, request):
        self.validate_profile(conn, request.llm_profile_id)
        if request.company_id and not conn.execute(
            "SELECT id FROM companies WHERE id=%s FOR KEY SHARE", (request.company_id,),
        ).fetchone():
            raise InvalidConfiguration("unknown company")
        if request.category_id and not conn.execute(
            "SELECT id FROM task_categories WHERE id=%s FOR KEY SHARE", (request.category_id,),
        ).fetchone():
            raise InvalidConfiguration("unknown task category")
        exp = conn.execute(
            "INSERT INTO explorations(description,goal) VALUES (%s,%s) RETURNING id",
            (request.description, request.goal),
        ).fetchone()["id"]
        origin = {"summary": request.goal, "description": request.description, "goal": request.goal}
        conn.execute(
            """INSERT INTO exploration_nodes(exploration_id,kind,state,origin,priority,payload)
               VALUES (%s,'fact','origin','system',0,%s)""", (exp, Jsonb(origin)),
        )
        task_id = conn.execute(
            """INSERT INTO tasks(name,description,goal,exploration_id,timeout_seconds,
                      llm_profile_id,category_id,coverage_enabled,company_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (request.name, request.description, request.goal, exp, request.timeout_seconds,
             request.llm_profile_id, request.category_id, request.coverage_enabled, request.company_id),
        ).fetchone()["id"]
        for rule in request.scope:
            add_operator_task_scope(conn, task_id, rule.kind, rule.value, rule.reason)
        for rule in request.constraints:
            conn.execute(
                """INSERT INTO task_constraints(exploration_id,kind,text,origin)
                   VALUES (%s,%s,%s,'operator')""", (exp, rule.kind, rule.text),
            )
        return self.get(conn, task_id)

    def scope(self, conn, task_id):
        rows = conn.execute("SELECT * FROM task_scope WHERE task_id=%s ORDER BY id", (task_id,))
        return [task_scope_record(row) for row in rows]

    def approved(self, conn, task_id):
        return tuple(
            (rule["kind"], str(rule["domain"] or rule["net"]))
            for rule in load_scope_rules(conn, task_id)
            if rule["kind"] in {"root_domain", "subdomain", "domain", "ip", "cidr"}
            and (rule["domain"] or rule["net"])
        )

    def constraints(self, conn, exp):
        return conn.execute(
            "SELECT kind,text FROM task_constraints WHERE exploration_id=%s ORDER BY id", (exp,),
        ).fetchall()

    def edit(self, conn, task, data):
        conn.execute(
            "UPDATE tasks SET name=coalesce(%s,name),description=coalesce(%s,description) WHERE id=%s",
            (data.name, data.description, task.id),
        )
        return self.get(conn, task.id)

    def new_run(self, conn, task):
        return conn.execute(
            "INSERT INTO agent_runs(task_id,state,max_workers) VALUES (%s,'running',1) RETURNING id",
            (task.id,),
        ).fetchone()["id"]

    def save(self, conn, task, previous):
        result = conn.execute(
            """UPDATE tasks SET status=%s,paused=%s,paused_at=%s,deadline_at=%s,
               first_run_at=%s,completed_at=%s,end_reason=%s
               WHERE id=%s AND status=%s AND deleted_at IS NULL""",
            (DB_STATUS.get(task.status, task.status), task.paused, task.paused_at, task.deadline_at,
             task.first_run_at, task.completed_at, task.end_reason, task.id, DB_STATUS.get(previous, previous)),
        )
        if not result.rowcount:
            raise Conflict("task state changed")

    def update_run(self, conn, task):
        result = conn.execute(
            """UPDATE agent_runs SET state=%s,finished_at=%s,error=%s,cancel_reason=%s
               WHERE id=%s AND task_id=%s AND finished_at IS NULL""",
            (RUN_STATUS.get(task.status, task.status), task.completed_at,
             task.end_reason if task.status == S.FAILED else "",
             task.end_reason if task.status in (S.STOPPED, S.TIMEOUT) else None,
             task.run_id, task.id),
        )
        if not result.rowcount:
            raise Conflict("run already finished")

    def delete(self, conn, task):
        conn.execute("UPDATE tasks SET deleted_at=now() WHERE id=%s", (task.id,))

    def unfinished(self, conn):
        conn.execute(
            """UPDATE agent_runs SET state='interrupted', finished_at=now(),cancel_reason='runtime lost'
               WHERE finished_at IS NULL AND state IN ('running','paused','queued')"""
        )
        return [entity(row) for row in conn.execute(
            SELECT_TASK + " AND t.status IN ('running','paused') FOR UPDATE OF t"
        ) if row["logical_status"] != S.INTERRUPTED]

    def audit(self, conn, task, action, previous=None, error=""):
        metadata = {"task_id": task.id, "run_id": task.run_id, "action": action,
                    "previous_status": previous, "status": task.status, "reason": error or task.end_reason}
        conn.execute(
            """INSERT INTO activity(exploration_id,kind,summary,metadata,is_error)
               VALUES (%s,'task_lifecycle',%s,%s,%s)""",
            (task.exploration_id, f"{action}: {task.status}", Jsonb(metadata), bool(error)),
        )

    def history(self, conn, task, after_id, limit):
        return conn.execute(
            """SELECT id,metadata,is_error,created_at FROM activity
               WHERE exploration_id=%s AND kind='task_lifecycle' AND id>%s ORDER BY id LIMIT %s""",
            (task.exploration_id, after_id, limit),
        ).fetchall()

    def interrupt_runs(self, conn, task_id):
        conn.execute(
            """UPDATE agent_runs SET state='interrupted',finished_at=now(),cancel_reason='shutdown'
               WHERE task_id=%s AND finished_at IS NULL""", (task_id,),
        )

    def dashboard(self, conn, task):
        assets = {r["type"]: r["n"] for r in conn.execute(
            """SELECT a.type,count(*) n FROM task_asset_links l JOIN assets a ON a.id=l.asset_id
               WHERE l.task_id=%s GROUP BY a.type""", (task.id,),
        )}
        findings = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status,count(*) n FROM findings WHERE task_id=%s GROUP BY status", (task.id,),
        )}
        intents = {r["state"]: r["n"] for r in conn.execute(
            """SELECT state,count(*) n FROM exploration_nodes
               WHERE exploration_id=%s AND kind='intent' GROUP BY state""", (task.exploration_id,),
        )}
        return {"task": task, "asset_counts": assets, "finding_counts": findings, "intent_counts": intents}

    def timeline(self, conn, task, after_id, limit):
        return conn.execute(
            """SELECT id,created_at,kind,summary,detail,metadata FROM activity
               WHERE exploration_id=%s AND id>%s ORDER BY id LIMIT %s""",
            (task.exploration_id, after_id, limit),
        ).fetchall()
