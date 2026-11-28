"""Persist manually entered company and task scope declarations."""

from psycopg import errors, sql

from ...database import Database
from .models import ScopeWrite


class ScopeStore:
    def __init__(self, db: Database, *, company: bool):
        self.db = db
        self.company = company
        self.table = sql.Identifier("company_scope" if company else "task_scope")
        self.owner_column = sql.Identifier("company_id" if company else "task_id")
        self.owner_table = sql.Identifier("companies" if company else "tasks")

    def list(self, owner_id, after_id, limit):
        with self.db.connect() as conn:
            owner = conn.execute(
                sql.SQL("SELECT id FROM {} WHERE id = %s").format(self.owner_table), (owner_id,),
            ).fetchone()
            if owner is None:
                return None
            rows = conn.execute(
                sql.SQL("SELECT * FROM {} WHERE {} = %s AND id > %s ORDER BY id LIMIT %s").format(
                    self.table, self.owner_column,
                ), (owner_id, after_id, limit),
            ).fetchall()
            return [self.present(row) for row in rows]

    @staticmethod
    def present(row):
        kind = row["kind"]
        if kind in ("domain", "root_domain", "subdomain"):
            row["value"] = row["domain"]
            if kind == "root_domain":
                row["kind"] = "domain"
        elif kind in ("ip", "cidr"):
            row["value"] = str(row["net"].network_address if kind == "ip" else row["net"])
        return row

    @staticmethod
    def scope_values(body: ScopeWrite):
        kind = body.kind
        domain = body.value if kind == "domain" else None
        net = body.value if kind in ("ip", "cidr") else None
        value = body.value if kind in ("icp", "keyword") else None
        return kind, domain, net, value

    def save(self, owner_id, body: ScopeWrite):
        kind, domain, net, value = self.scope_values(body)
        try:
            with self.db.connect() as conn:
                if self.company:
                    if domain is not None:
                        conflict = sql.SQL("company_id, domain")
                    elif net is not None:
                        conflict = sql.SQL("company_id, kind, net")
                    else:
                        conflict = sql.SQL("company_id, kind, value")
                    row = conn.execute(
                        sql.SQL("""
                            INSERT INTO company_scope (company_id, kind, domain, net, value, raw, reason)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT ({}) DO UPDATE SET reason = EXCLUDED.reason
                            RETURNING *
                        """).format(conflict),
                        (owner_id, kind, domain, net, value, body.value, body.reason),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        INSERT INTO task_scope (task_id, kind, domain, net, value, reason, source)
                        VALUES (%s, %s, %s, %s, %s, %s, 'manual')
                        ON CONFLICT (
                            task_id, kind, COALESCE(domain, ''), COALESCE(net::text, ''),
                            COALESCE(company_id, 0), COALESCE(value, '')
                        ) DO UPDATE SET reason = EXCLUDED.reason
                        RETURNING *
                        """,
                        (owner_id, "root_domain" if kind == "domain" else kind, domain, net, value, body.reason),
                    ).fetchone()
            return self.present(row)
        except errors.ForeignKeyViolation:
            return None

    def update(self, owner_id, scope_id, body: ScopeWrite):
        kind, domain, net, value = self.scope_values(body)
        with self.db.connect() as conn:
            if self.company:
                row = conn.execute(
                    """
                    UPDATE company_scope SET kind = %s, domain = %s, net = %s,
                        value = %s, raw = %s, reason = %s
                    WHERE company_id = %s AND id = %s RETURNING *
                    """, (kind, domain, net, value, body.value, body.reason, owner_id, scope_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    UPDATE task_scope SET kind = %s, domain = %s, net = %s,
                        value = %s, reason = %s, source = 'manual', company_id = NULL, expanded = false
                    WHERE task_id = %s AND id = %s RETURNING *
                    """, ("root_domain" if kind == "domain" else kind, domain, net, value, body.reason, owner_id, scope_id),
                ).fetchone()
            return self.present(row) if row is not None else None

    def delete(self, owner_id, scope_id):
        with self.db.connect() as conn:
            return conn.execute(
                sql.SQL("DELETE FROM {} WHERE {} = %s AND id = %s RETURNING id").format(
                    self.table, self.owner_column,
                ), (owner_id, scope_id),
            ).fetchone()
