"""Reusable Skills knowledge base."""

from psycopg import errors

from ..graphs.common import Description, Label, RequestBody


class SkillWrite(RequestBody):
    key: Label
    name: Label
    description: Description = ""
    content: Description = ""
    enabled: bool = True


class SkillService:
    def __init__(self, database):
        self.database = database

    def list(self, after_key="", limit=50):
        with self.database.connect() as conn:
            return conn.execute(
                """
                SELECT * FROM skills WHERE key > %s ORDER BY key LIMIT %s
                """, (after_key, limit),
            ).fetchall()

    def upsert(self, body: SkillWrite):
        with self.database.connect() as conn:
            return conn.execute(
                """
                INSERT INTO skills (key, name, description, content, enabled)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (key) DO UPDATE SET
                    name = EXCLUDED.name, description = EXCLUDED.description,
                    content = EXCLUDED.content, enabled = EXCLUDED.enabled,
                    updated_at = now()
                RETURNING *
                """, (body.key, body.name, body.description, body.content, body.enabled),
            ).fetchone()

    def delete(self, key):
        with self.database.connect() as conn:
            return conn.execute("DELETE FROM skills WHERE key = %s RETURNING key", (key,)).fetchone()

    def record_use(self, key, task_id=None):
        with self.database.connect() as conn:
            return conn.execute(
                "INSERT INTO skill_usage (skill_key, task_id) VALUES (%s, %s) RETURNING *",
                (key, task_id),
            ).fetchone()
