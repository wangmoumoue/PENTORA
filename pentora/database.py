"""PostgreSQL connections and startup schema migrations."""

import psycopg
from psycopg.rows import dict_row

from .governance.schema import TARGET_APPROVAL_SCHEMA
from .graphs.asset.asset_alignment import ASSET_ALIGNMENT_SCHEMA
from .graphs.asset.catalog_schema import CATALOG_SCHEMA
from .graphs.asset.schema import ARTEX_ASSET_COLUMNS_SCHEMA, ASSET_DETAILS_SCHEMA, ASSET_GRAPH_SCHEMA
from .graphs.exploration.schema import (
    EXPLORATION_AUDIT_COLUMNS,
    EXPLORATION_COMPATIBILITY_COLUMNS,
    EXPLORATION_SCHEMA,
)
from .graphs.integrity import GRAPH_INTEGRITY_SCHEMA
from .tasks.schema import TASK_MANAGEMENT_SCHEMA
from .evidence.schema import EVIDENCE_SCHEMA, EVIDENCE_REVIEW_SCHEMA
from .tools.schema import TOOL_FOUNDATION_SCHEMA

# Serialize initialization across server processes connected to the same database.
SCHEMA_LOCK = 802737341900931
MIGRATIONS = {
    1: (
        """
        CREATE TABLE tasks (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            goal TEXT NOT NULL,
            scope TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('created', 'running', 'paused', 'stopped')),
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE task_activity (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            task_id BIGINT NOT NULL REFERENCES tasks(id),
            action TEXT NOT NULL,
            previous_status TEXT,
            status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        )
        """,
        "CREATE INDEX task_activity_task_id_id ON task_activity (task_id, id)",
    ),
    2: ASSET_GRAPH_SCHEMA,
    3: ASSET_DETAILS_SCHEMA,
    4: ARTEX_ASSET_COLUMNS_SCHEMA,
    5: CATALOG_SCHEMA,
    6: ASSET_ALIGNMENT_SCHEMA,
    7: EXPLORATION_SCHEMA,
    8: EXPLORATION_AUDIT_COLUMNS,
    9: EXPLORATION_COMPATIBILITY_COLUMNS,
    10: GRAPH_INTEGRITY_SCHEMA,
    11: TASK_MANAGEMENT_SCHEMA,
    12: TOOL_FOUNDATION_SCHEMA + EVIDENCE_SCHEMA,
    13: EVIDENCE_REVIEW_SCHEMA,
    14: TARGET_APPROVAL_SCHEMA,
}


class Database:
    def __init__(self, dsn):
        self.dsn = dsn

    def connect(self):
        # Exiting the connection context commits on success and rolls back on error.
        return psycopg.connect(self.dsn, connect_timeout=5, row_factory=dict_row)

    def initialize(self):
        with self.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
            conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            applied = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
            if applied.difference(MIGRATIONS):
                raise RuntimeError("database contains unsupported schema migrations")
            for version, statements in sorted(MIGRATIONS.items()):
                if version in applied:
                    continue
                for statement in statements:
                    conn.execute(statement)
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
