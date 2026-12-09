"""PostgreSQL connections and startup schema migrations."""

from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ARTEX_SCHEMA_LOCK = 7337741001
ARTEX_SQL = Path(__file__).with_name("artex_sql")
ARTEX_LEDGER_COLUMNS = {"version", "name", "checksum", "applied_at"}


class Database:
    def __init__(self, dsn):
        self.dsn = dsn

    def connect(self):
        # Exiting the connection context commits on success and rolls back on error.
        return psycopg.connect(self.dsn, connect_timeout=5, row_factory=dict_row)

    def initialize(self):
        """Initialize or verify the pinned ARTEX schema."""
        with self.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (ARTEX_SCHEMA_LOCK,))
            conn.execute("SET LOCAL search_path TO public")
            columns = {
                row["column_name"]
                for row in conn.execute("""
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'schema_migrations'
                """)
            }
            if columns and columns != ARTEX_LEDGER_COLUMNS:
                raise RuntimeError("database has a non-ARTEX migration ledger; initialize with an empty database")
            if not columns:
                existing = conn.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_tables WHERE schemaname = 'public'
                    ) AS present
                """).fetchone()["present"]
                if existing:
                    raise RuntimeError("cannot initialize a database that has tables but no migration ledger")
                conn.execute((ARTEX_SQL / "schema.sql").read_text(encoding="utf-8"))
                conn.execute("""
                    CREATE TABLE schema_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT,
                        checksum TEXT,
                        applied_at TIMESTAMPTZ DEFAULT now()
                    )
                """)
            self._apply_artex(conn)

    @staticmethod
    def _apply_artex(conn):
        files = {
            int(path.name.split("_", 1)[0]): path
            for path in sorted((ARTEX_SQL / "migrations").glob("*.sql"))
        }
        if list(files) != list(range(1, 30)):
            raise RuntimeError("pinned ARTEX migrations 0001–0029 are incomplete")
        applied = {
            row["version"]: row
            for row in conn.execute("SELECT version, name, checksum FROM schema_migrations")
        }
        if applied.keys() - files.keys():
            raise RuntimeError("database contains unsupported ARTEX schema migrations")
        latest = max(applied, default=0)
        for version, path in files.items():
            content = path.read_bytes().replace(b"\r\n", b"\n")
            checksum = sha256(content).hexdigest()
            if version in applied:
                # ARTEX hashes the checkout bytes. Older local ledgers used CRLF.
                windows_checksum = sha256(content.replace(b"\n", b"\r\n")).hexdigest()
                row = applied[version]
                if row["name"] != path.name or row["checksum"] not in {checksum, windows_checksum}:
                    raise RuntimeError(f"schema migration {version:04d} differs from the pinned ARTEX revision")
                continue
            if version < latest:
                raise RuntimeError(f"schema migration {version:04d} is missing from the database ledger")
            conn.execute(content.decode("utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                (version, path.name, checksum),
            )
