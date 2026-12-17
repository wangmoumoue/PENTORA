"""PostgreSQL connections and PENTORA schema initialization."""

from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

SCHEMA_LOCK = 7337741001
SCHEMA_SQL = Path(__file__).with_name("pentora_sql")
CORE_VERSION = 33
V32_CHECKSUM = "005bdecc34bf22c655aaf8e199f6fcdf74e4729eb3714760d0e5516b4b6da7f9"
PREVIOUS_CORE_VERSION = 31
PREVIOUS_CORE_CHECKSUM = "a94bed63a3e18042d36e095fb1a0b3db07c30c11e84f14857add010c83c080b3"
CORE_NAME = "pentora_core"
LEGACY_COLUMNS = {"version", "applied_at"}
LEDGER_COLUMNS = LEGACY_COLUMNS | {"name", "checksum"}


class Database:
    def __init__(self, dsn):
        self.dsn = dsn

    def connect(self):
        return psycopg.connect(self.dsn, connect_timeout=5, row_factory=dict_row)

    def initialize(self):
        """Initialize an empty database or verify its PENTORA migration ledger."""
        self._initialize(upgrade=False)

    def upgrade_to_core(self):
        """Apply the current schema to a supported legacy database."""
        self._initialize(upgrade=True)

    def _initialize(self, *, upgrade):
        baseline = (SCHEMA_SQL / "schema.sql").read_text(encoding="utf-8")
        checksum = sha256(baseline.encode()).hexdigest()
        with self.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
            conn.execute("SET LOCAL search_path TO public")
            columns = {
                row["column_name"]
                for row in conn.execute("""
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'schema_migrations'
                """)
            }
            if not columns:
                if conn.execute("SELECT 1 FROM pg_tables WHERE schemaname = 'public' LIMIT 1").fetchone():
                    raise RuntimeError("cannot initialize a database that has tables but no migration ledger")
                conn.execute("SET LOCAL check_function_bodies TO false")
                conn.execute(baseline)
                conn.execute("""
                    CREATE TABLE schema_migrations (
                        version integer PRIMARY KEY,
                        name text,
                        checksum text,
                        applied_at timestamptz NOT NULL DEFAULT now()
                    )
                """)
            else:
                applied = {
                    row["version"]: row for row in conn.execute("SELECT * FROM schema_migrations")
                }
                if CORE_VERSION in applied:
                    core = applied[CORE_VERSION]
                    if max(applied) != CORE_VERSION or core.get("name") != CORE_NAME or core.get("checksum") != checksum:
                        raise RuntimeError("database migration ledger differs from the PENTORA MVP baseline")
                    return
                if not upgrade:
                    raise RuntimeError("legacy database requires an explicit PENTORA MVP schema upgrade")
                if 32 in applied:
                    previous = applied[32]
                    if max(applied) != 32 or previous.get("name") != CORE_NAME or previous.get("checksum") != V32_CHECKSUM:
                        raise RuntimeError("database migration ledger differs from the version 32 baseline")
                elif PREVIOUS_CORE_VERSION in applied:
                    previous = applied[PREVIOUS_CORE_VERSION]
                    if (
                        max(applied) != PREVIOUS_CORE_VERSION
                        or previous.get("name") != CORE_NAME
                        or previous.get("checksum") != PREVIOUS_CORE_CHECKSUM
                    ):
                        raise RuntimeError("database migration ledger differs from the previous PENTORA baseline")
                else:
                    if columns == LEGACY_COLUMNS and set(applied) == set(range(1, 31)):
                        conn.execute("ALTER TABLE schema_migrations ADD COLUMN name text, ADD COLUMN checksum text")
                        migration = "upgrade_legacy.sql"
                    elif columns == LEDGER_COLUMNS and set(applied) == set(range(1, 30)):
                        migration = "upgrade_pentora.sql"
                    else:
                        raise RuntimeError("unsupported legacy migration ledger")
                    conn.execute((SCHEMA_SQL / "prune.sql").read_text(encoding="utf-8"))
                    conn.execute((SCHEMA_SQL / migration).read_text(encoding="utf-8"))
                if 32 not in applied:
                    conn.execute((SCHEMA_SQL / "trim_columns.sql").read_text(encoding="utf-8"))
                conn.execute((SCHEMA_SQL / "finding_candidate.sql").read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                (CORE_VERSION, CORE_NAME, checksum),
            )
