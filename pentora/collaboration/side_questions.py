"""Read stored side questions from earlier installations."""

from ..tasks.service import TaskService


class SideQuestionService:
    def __init__(self, database):
        self.database = database

    def list(self, task_id, after_id=0, limit=50):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            if conn.execute("SELECT to_regclass('side_questions') AS relation").fetchone()["relation"] is None:
                return []
            return conn.execute(
                "SELECT * FROM side_questions WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
                (task_id, after_id, limit),
            ).fetchall()
