"""Synchronize built-in tool metadata with the database."""

from psycopg.types.json import Jsonb

from .offline import OFFLINE_TOOLS


def seed_catalog(conn):
    for key, adapter in OFFLINE_TOOLS.items():
        conn.execute(
            """
            INSERT INTO tools (key, description, schema) VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET description = EXCLUDED.description, schema = EXCLUDED.schema
            WHERE (tools.description, tools.schema) IS DISTINCT FROM (EXCLUDED.description, EXCLUDED.schema)
            """, (key, adapter.description, Jsonb(adapter.input_model.model_json_schema())),
        )
