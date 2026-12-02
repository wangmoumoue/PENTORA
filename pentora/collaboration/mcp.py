"""Minimal lab-only MCP server registry and tool discovery."""

from typing import Annotated
from urllib.parse import urlsplit

import httpx
from pydantic import Field
from psycopg.types.json import Jsonb

from ..graphs.common import Description, Label, RequestBody


class MCPServerWrite(RequestBody):
    name: Label
    url: Annotated[str, Field(min_length=1, max_length=2000)]
    enabled: bool = True
    headers: dict = Field(default_factory=dict)


class MCPService:
    def __init__(self, database):
        self.database = database

    @staticmethod
    def _check_url(url):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("MCP server must be a local lab endpoint")

    def list(self, after_id=0, limit=50):
        with self.database.connect() as conn:
            return conn.execute(
                "SELECT * FROM mcp_servers WHERE id > %s ORDER BY id LIMIT %s",
                (after_id, limit),
            ).fetchall()

    def create(self, body: MCPServerWrite):
        self._check_url(body.url)
        with self.database.connect() as conn:
            return conn.execute(
                """
                INSERT INTO mcp_servers (name, url, enabled, headers)
                VALUES (%s, %s, %s, %s) RETURNING *
                """, (body.name, body.url, body.enabled, Jsonb(body.headers)),
            ).fetchone()

    def update(self, server_id, body: MCPServerWrite):
        self._check_url(body.url)
        with self.database.connect() as conn:
            row = conn.execute(
                """
                UPDATE mcp_servers SET name = %s, url = %s, enabled = %s, headers = %s, updated_at = now()
                WHERE id = %s RETURNING *
                """, (body.name, body.url, body.enabled, Jsonb(body.headers), server_id),
            ).fetchone()
            if row is None:
                raise LookupError("MCP server not found")
            return row

    def delete(self, server_id):
        with self.database.connect() as conn:
            return conn.execute(
                "DELETE FROM mcp_servers WHERE id = %s RETURNING id", (server_id,),
            ).fetchone()

    def refresh(self, server_id):
        with self.database.connect() as conn:
            server = conn.execute(
                "SELECT * FROM mcp_servers WHERE id = %s", (server_id,),
            ).fetchone()
            if server is None:
                raise LookupError("MCP server not found")
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        try:
            response = httpx.post(
                server["url"], json=payload, headers=server["headers"] or {}, timeout=10,
            )
            data = response.json()
            tools = data.get("result", {}).get("tools", [])
        except Exception as exc:
            raise ValueError(f"MCP tools/list failed: {exc}") from exc
        with self.database.connect() as conn:
            for tool in tools:
                name = str(tool.get("name") or "").strip()
                if not name:
                    continue
                conn.execute(
                    """
                    INSERT INTO mcp_tools_cache (server_id, name, description, input_schema)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (server_id, name) DO UPDATE SET
                        description = EXCLUDED.description,
                        input_schema = EXCLUDED.input_schema,
                        updated_at = now()
                    """, (
                        server_id, name, str(tool.get("description") or ""),
                        Jsonb(tool.get("inputSchema") or {}),
                    ),
                )
            return conn.execute(
                "SELECT * FROM mcp_tools_cache WHERE server_id = %s ORDER BY name", (server_id,),
            ).fetchall()

    def tools(self, server_id):
        with self.database.connect() as conn:
            return conn.execute(
                "SELECT * FROM mcp_tools_cache WHERE server_id = %s ORDER BY name", (server_id,),
            ).fetchall()

    def call(self, server_id, tool_name, arguments):
        with self.database.connect() as conn:
            server = conn.execute(
                "SELECT * FROM mcp_servers WHERE id = %s", (server_id,),
            ).fetchone()
            if server is None:
                raise LookupError("MCP server not found")
            if not server["enabled"]:
                raise ValueError("MCP server is disabled")
        self._check_url(server["url"])
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        try:
            response = httpx.post(
                server["url"], json=payload, headers=server["headers"] or {}, timeout=30,
            )
            data = response.json()
        except Exception as exc:
            raise ValueError(f"MCP tools/call failed: {exc}") from exc
        if data.get("error"):
            raise ValueError(f"MCP tools/call error: {data['error']}")
        result = data.get("result")
        if not isinstance(result, dict):
            result = {"content": result}
        return result
