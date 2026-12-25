"""读写 PostgreSQL 中的任务记录，由服务层控制事务的提交和回滚。"""

from psycopg.types.json import Jsonb

from ..graphs.exploration.service import ExplorationService
from ..governance.access import load_scope_rules
from ..graphs.asset.scope import add_operator_task_scope, task_scope_record
from .lifecycle import Conflict, InvalidConfiguration, TaskNotFound
from .models import Task, TaskStatus as S

# 沿用现有数据库约束，通过最近一次运行的状态区分手动终止和正常完成。
# 终止原因由操作人员填写，不能用于判断任务如何结束。
SELECT_TASK = """
    SELECT t.*, r.id AS run_id,
        CASE WHEN t.status='done' AND r.state IN ('stopped','interrupted') THEN 'stopped'
             WHEN t.status='done' THEN 'completed'
             WHEN t.status='paused' AND t.end_reason IN ('interrupted','planning_review','planning_needs_attention','planning_context_too_large','goal_model_unavailable') THEN 'interrupted'
             ELSE t.status END AS logical_status
    FROM tasks t LEFT JOIN LATERAL (
        SELECT id,state FROM agent_runs WHERE task_id=t.id ORDER BY id DESC LIMIT 1
    ) r ON true WHERE t.deleted_at IS NULL
"""
DB_STATUS = {S.STOPPED: "done", S.COMPLETED: "done", S.INTERRUPTED: "paused"}
RUN_STATUS = {S.TIMEOUT: "stopped", S.COMPLETED: "done"}


# 将查询结果转换为 Task 对象，并使用映射后的业务状态。
def entity(row):
    return Task.model_validate({**row, "status": row["logical_status"]})


class TaskRepository:
    # 保存数据库连接工厂，供服务层开启事务。
    def __init__(self, database, exploration=None):
        self.exploration = exploration or ExplorationService(database)
        self.transaction = database.connect
        self.read_connection = database.connect

    # 根据编号查询任务，修改前可对任务行加锁。
    def get(self, conn, task_id, *, lock=False):
        statement = SELECT_TASK + " AND t.id=%s" + (" FOR UPDATE OF t" if lock else "")
        row = conn.execute(statement, (task_id,)).fetchone()
        if not row:
            raise TaskNotFound(f"task {task_id} not found")
        return entity(row)

    # 按任务编号升序分页查询，支持按业务状态筛选。
    def list(self, conn, after_id, limit, status):
        rows = conn.execute(
            "SELECT * FROM (" + SELECT_TASK + """) q WHERE id > %s
            AND (%s::text IS NULL OR logical_status=%s) ORDER BY id LIMIT %s""",
            (after_id, status, status, limit),
        )
        return [entity(row) for row in rows]

    def goal_inputs(self, conn, task):
        # 与任务行锁配合，禁止在本次核验及提交间撤销已读取的批准条目。
        rows = conn.execute(
            "SELECT company_id FROM task_scope WHERE task_id=%s ORDER BY id FOR SHARE",
            (task.id,),
        ).fetchall()
        companies = {r["company_id"] for r in rows if r["company_id"]} | {task.company_id}
        if companies - {None}:
            conn.execute("SELECT id FROM company_scope WHERE company_id=ANY(%s) ORDER BY id FOR SHARE",
                         (sorted(companies - {None}),)).fetchall()
        conn.execute("SELECT id FROM task_constraints WHERE exploration_id=%s ORDER BY id FOR SHARE",
                     (task.exploration_id,)).fetchall()
        if task.llm_profile_id is not None:
            return conn.execute(
                "SELECT id, format, model, base_url, updated_at FROM llm_profiles WHERE id=%s FOR SHARE",
                (task.llm_profile_id,),
            ).fetchone()

    # 如果指定了模型配置，检查该配置是否存在。
    def validate_profile(self, conn, profile_id):
        if profile_id is not None and not conn.execute(
            "SELECT id FROM llm_profiles WHERE id=%s FOR KEY SHARE", (profile_id,),
        ).fetchone():
            raise InvalidConfiguration("unknown model profile")

    # 在同一事务中创建探索、初始事实节点、任务、授权范围和执行约束。
    def create(self, conn, request):
        # 检查指定的模型配置是否存在。
        self.validate_profile(conn, request.llm_profile_id)
        # 查询 companies，确认指定的公司存在。
        if request.company_id and not conn.execute(
            "SELECT id FROM companies WHERE id=%s FOR KEY SHARE", (request.company_id,),
        ).fetchone():
            raise InvalidConfiguration("unknown company")
        # 查询 task_categories，确认指定的任务分类存在。
        if request.category_id and not conn.execute(
            "SELECT id FROM task_categories WHERE id=%s FOR KEY SHARE", (request.category_id,),
        ).fetchone():
            raise InvalidConfiguration("unknown task category")
        # 探索、起始事实和约束与任务共用当前事务。
        exp = self.exploration.initialize_in(conn, request.goal, request.description, request.constraints)
        # 将任务信息和配置写入 tasks，关联探索编号并取得任务编号。
        task_id = conn.execute(
            """INSERT INTO tasks(name,description,goal,exploration_id,timeout_seconds,
                      llm_profile_id,category_id,coverage_enabled,company_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (request.name, request.description, request.goal, exp, request.timeout_seconds,
             request.llm_profile_id, request.category_id, request.coverage_enabled, request.company_id),
        ).fetchone()["id"]
        # 按任务编号逐条登记操作员提交的授权范围。
        for rule in request.scope:
            add_operator_task_scope(conn, task_id, rule.kind, rule.value, rule.reason)
        # 按任务编号查询并返回新建的任务。
        return self.get(conn, task_id)

    # 查询直接登记在任务上的范围条目，并整理为接口返回格式。
    def scope(self, conn, task_id):
        rows = conn.execute("SELECT * FROM task_scope WHERE task_id=%s ORDER BY id", (task_id,))
        return [task_scope_record(row) for row in rows]

    # 汇总任务及关联公司已批准的域名、IP 和网段，供运行时使用。
    def approved(self, conn, task_id):
        return tuple(
            (rule["kind"], str(rule["domain"] or rule["net"]))
            for rule in load_scope_rules(conn, task_id)
            if rule["kind"] in {"root_domain", "subdomain", "domain", "ip", "cidr"}
            and (rule["domain"] or rule["net"])
        )

    # 按探索编号查询执行约束的类型和内容。
    def constraints(self, conn, exp):
        return conn.execute(
            "SELECT kind,text FROM task_constraints WHERE exploration_id=%s ORDER BY id", (exp,),
        ).fetchall()

    # 更新任务名称或描述，保留未指定的字段并返回最新记录。
    def edit(self, conn, task, data):
        if "llm_profile_id" in data.model_fields_set:
            conn.execute(
                "UPDATE tasks SET name=coalesce(%s,name),description=coalesce(%s,description),"
                "llm_profile_id=%s WHERE id=%s",
                (data.name, data.description, data.llm_profile_id, task.id),
            )
        else:
            conn.execute(
                "UPDATE tasks SET name=coalesce(%s,name),description=coalesce(%s,description) WHERE id=%s",
                (data.name, data.description, task.id),
            )
        return self.get(conn, task.id)

    # 只预取序列号，执行器确认后再与任务状态一起写入批次。
    def reserve_run(self, conn):
        return conn.execute(
            "SELECT nextval(pg_get_serial_sequence('agent_runs','id')) AS id"
        ).fetchone()["id"]

    def new_run(self, conn, task, max_workers=1):
        conn.execute(
            """INSERT INTO agent_runs(id,task_id,state,max_workers)
               OVERRIDING SYSTEM VALUE VALUES (%s,%s,'running',%s)""",
            (task.run_id, task.id, max_workers),
        )

    # 仅在原状态仍匹配时更新任务状态、时间和结束原因。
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

    # 更新当前未结束的运行批次，防止覆盖已经保存的最终结果。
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

    # 写入删除时间，保留任务及关联数据。
    def delete(self, conn, task):
        conn.execute("UPDATE tasks SET deleted_at=now() WHERE id=%s", (task.id,))

    # 将遗留的未结束批次标记为中断，并锁定需要校正状态的任务。
    def unfinished(self, conn):
        conn.execute(
            """UPDATE agent_runs SET state='interrupted', finished_at=now(),cancel_reason='runtime lost'
               WHERE finished_at IS NULL AND state IN ('running','paused','queued')"""
        )
        return [entity(row) for row in conn.execute(
            SELECT_TASK + " AND t.status IN ('running','paused') FOR UPDATE OF t"
        ) if row["logical_status"] != S.INTERRUPTED]

    # 记录任务操作、状态变化、运行批次和失败原因。
    def audit(self, conn, task, action, previous=None, error="", *, requested="", summary=None):
        metadata = {"task_id": task.id, "run_id": task.run_id, "action": action,
                    "previous_status": previous, "status": task.status, "reason": error or task.end_reason}
        if summary:
            metadata["execution"] = summary
        if requested:
            metadata["requested_reason"] = requested
        conn.execute(
            """INSERT INTO activity(exploration_id,kind,summary,metadata,is_error)
               VALUES (%s,'task_lifecycle',%s,%s,%s)""",
            (task.exploration_id, f"{action}: {task.status}", Jsonb(metadata), bool(error)),
        )

    # 按活动编号分页查询任务的生命周期记录。
    def history(self, conn, task, after_id, limit):
        return conn.execute(
            """SELECT id,metadata,is_error,created_at FROM activity
               WHERE exploration_id=%s AND kind='task_lifecycle' AND id>%s ORDER BY id LIMIT %s""",
            (task.exploration_id, after_id, limit),
        ).fetchall()

    # 将指定任务尚未结束的运行批次标记为中断，记录结束时间和原因。
    def interrupt_runs(self, conn, task_id):
        conn.execute(
            """UPDATE agent_runs SET state='interrupted',finished_at=now(),cancel_reason='shutdown'
               WHERE task_id=%s AND finished_at IS NULL""", (task_id,),
        )

    # 按类型或状态统计任务关联的资产、发现项和工作节点数量。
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

    # 按活动编号升序分页查询任务所属探索的全部类型活动。
    def timeline(self, conn, task, after_id, limit):
        return conn.execute(
            """SELECT id,created_at,kind,summary,detail,metadata FROM activity
               WHERE exploration_id=%s AND id>%s ORDER BY id LIMIT %s""",
            (task.exploration_id, after_id, limit),
        ).fetchall()
