"""Side questions answered by the Main Agent."""

from typing import Annotated

from pydantic import Field

from ..agents.main_agent import MainAgent
from ..graphs.common import RequestBody
from ..tasks.service import TaskService


class SideQuestionWrite(RequestBody):
    question: Annotated[str, Field(min_length=1, max_length=4000)]


class SideQuestionService:
    def __init__(self, database, provider=None):
        self.database = database
        self.provider = provider

    def ask(self, task_id, question):
        answer = MainAgent(self.database, self.provider).message(task_id, question)
        model = getattr(self.provider, "model", "") if self.provider is not None else ""
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            row = conn.execute(
                """
                INSERT INTO side_questions (task_id, question, answer, model)
                VALUES (%s, %s, %s, %s) RETURNING *
                """, (task_id, question, answer["reply"], model),
            ).fetchone()
        return row

    def list(self, task_id, after_id=0, limit=50):
        with self.database.connect() as conn:
            TaskService.read_task(conn, task_id)
            return conn.execute(
                "SELECT * FROM side_questions WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
                (task_id, after_id, limit),
            ).fetchall()
