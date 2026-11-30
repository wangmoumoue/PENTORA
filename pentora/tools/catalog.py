"""Synchronize built-in tool metadata with the database."""

from psycopg.types.json import Jsonb

from .registry import TOOLS


def seed_catalog(conn):
    for key, adapter in TOOLS.items():
        conn.execute(
            """
            INSERT INTO tools (key, description, schema, output_schema, category)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET description = EXCLUDED.description,
                schema = EXCLUDED.schema, output_schema = EXCLUDED.output_schema,
                category = EXCLUDED.category
            WHERE (tools.description, tools.schema, tools.output_schema, tools.category)
                IS DISTINCT FROM (
                    EXCLUDED.description, EXCLUDED.schema, EXCLUDED.output_schema, EXCLUDED.category
                )
            """, (
                key,
                adapter.description,
                Jsonb(adapter.input_model.model_json_schema()),
                Jsonb(adapter.output_model.model_json_schema()),
                adapter.category,
            ),
        )
