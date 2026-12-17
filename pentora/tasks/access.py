"""供各业务模块在自己的事务中校验任务归属及可写性。"""

from .lifecycle import Conflict, TaskNotFound


def require_task(conn, task_id, *, writable=False, lock=False, missing=TaskNotFound):
    # 写操作保持共享行锁，任务结算和软删除必须等本事务结束。
    query = "SELECT id, exploration_id, status FROM tasks WHERE id=%s AND deleted_at IS NULL"
    row = conn.execute(query + (" FOR SHARE" if writable or lock else ""), (task_id,)).fetchone()
    if not row:
        raise missing("task not found")
    if writable and row["status"] in ("done", "failed", "timeout"):
        raise Conflict("finished task history is read-only")
    return row
