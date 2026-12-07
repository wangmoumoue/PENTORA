"""PostgreSQL connections and startup schema migrations."""

import psycopg
from psycopg.rows import dict_row

from .agents.schema import AGENT_ENGINE_SCHEMA, AGENT_RUNTIME_SCHEMA
from .collaboration.schema import COLLABORATION_SCHEMA
from .findings.schema import FINDINGS_SCHEMA
from .governance.schema import TARGET_APPROVAL_SCHEMA
from .graphs.asset.asset_alignment import ASSET_ALIGNMENT_SCHEMA
from .graphs.asset.artex_alignment import ASSET_INDEX_ALIGNMENT_SCHEMA
from .graphs.asset.catalog_schema import ASSET_TYPE_SCHEMA, CATALOG_SCHEMA
from .graphs.asset.schema import ARTEX_ASSET_COLUMNS_SCHEMA, ASSET_DETAILS_SCHEMA, ASSET_GRAPH_SCHEMA
from .graphs.exploration.artex_alignment import EXPLORATION_NODE_ALIGNMENT_SCHEMA
from .graphs.exploration.schema import (
    EXPLORATION_AUDIT_COLUMNS,
    EXPLORATION_COMPATIBILITY_COLUMNS,
    EXPLORATION_INTENT_SCHEMA,
    EXPLORATION_SCHEMA,
)
from .graphs.integrity import GRAPH_INTEGRITY_SCHEMA
from .schema_followup import SCHEMA_FOLLOWUP, TASK_CONSTRAINT_ALIGNMENT
from .tasks.artex_alignment import TASK_EXPLORATION_ALIGNMENT_SCHEMA
from .tasks.trigger_alignment import TASK_TRIGGER_ALIGNMENT_SCHEMA
from .tasks.schema import TASK_ENVIRONMENT_SCHEMA, TASK_MANAGEMENT_SCHEMA
from .evidence.schema import EVIDENCE_SCHEMA, EVIDENCE_REVIEW_SCHEMA
from .tools.schema import (
    TOOL_AGENT_ALIGNMENT_SCHEMA,
    TOOL_COLLECTION_SCHEMA,
    TOOL_FOUNDATION_SCHEMA,
    TOOL_USAGE_ALIGNMENT_SCHEMA,
)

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
    15: TASK_ENVIRONMENT_SCHEMA,
    16: ASSET_TYPE_SCHEMA,
    17: EXPLORATION_INTENT_SCHEMA,
    18: TOOL_COLLECTION_SCHEMA,
    19: TASK_EXPLORATION_ALIGNMENT_SCHEMA,
    20: EXPLORATION_NODE_ALIGNMENT_SCHEMA,
    21: ASSET_INDEX_ALIGNMENT_SCHEMA,
    22: TOOL_USAGE_ALIGNMENT_SCHEMA,
    23: SCHEMA_FOLLOWUP,
    24: TASK_TRIGGER_ALIGNMENT_SCHEMA,
    25: TASK_CONSTRAINT_ALIGNMENT,
    26: TOOL_AGENT_ALIGNMENT_SCHEMA,
    27: AGENT_ENGINE_SCHEMA,
    28: FINDINGS_SCHEMA,
    29: COLLABORATION_SCHEMA,
    30: AGENT_RUNTIME_SCHEMA,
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
