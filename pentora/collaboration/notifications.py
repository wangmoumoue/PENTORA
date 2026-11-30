"""Persistent task notifications."""

from psycopg.types.json import Jsonb


class NotificationService:
    def __init__(self, database):
        self.database = database

    def create(self, task_id, kind, title, body=""):
        with self.database.connect() as conn:
            return conn.execute(
                """
                INSERT INTO notifications (task_id, kind, title, body)
                VALUES (%s, %s, %s, %s) RETURNING *
                """, (task_id, kind, title, body),
            ).fetchone()

    def list(self, task_id=None, after_id=0, limit=50, unread_only=False):
        with self.database.connect() as conn:
            query = "SELECT * FROM notifications WHERE id > %s"
            params = [after_id]
            if task_id is not None:
                query += " AND task_id = %s"
                params.append(task_id)
            if unread_only:
                query += " AND read_at IS NULL"
            return conn.execute(query + " ORDER BY id LIMIT %s", [*params, limit]).fetchall()

    def mark_read(self, notification_id):
        with self.database.connect() as conn:
            return conn.execute(
                "UPDATE notifications SET read_at = now() WHERE id = %s RETURNING *",
                (notification_id,),
            ).fetchone()
