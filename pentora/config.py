"""Load local settings from defaults, JSON and environment overrides."""

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_dsn: str
    port: int
    log_level: str
    log_format: str = "text"
    agent_mode: str = "disabled"

    @classmethod
    def load(cls):
        explicit = os.environ.get("PENTORA_CONFIG")
        path = Path(explicit or "config.json").expanduser().resolve()
        data = json.loads(path.read_text(encoding="utf-8-sig")) if explicit or path.exists() else {}
        if not isinstance(data, dict):
            raise ValueError("config must be a JSON object")
        database = data.get("database", {})
        server = data.get("server", {})
        if not isinstance(database, dict) or not isinstance(server, dict):
            raise ValueError("database and server must be JSON objects")

        dsn = os.environ.get("PENTORA_PG_DSN", database.get("dsn"))
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("set PENTORA_PG_DSN or database.dsn")

        port = os.environ.get("PENTORA_PORT", server.get("port", 8787))
        if type(port) not in (str, int) or not 1 <= int(port) <= 65535:
            raise ValueError("port must be an integer from 1 to 65535")
        level = os.environ.get("PENTORA_LOG_LEVEL", data.get("log_level", "INFO"))
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError("invalid log level")
        log_format = os.environ.get("PENTORA_LOG_FORMAT", data.get("log_format", "text"))
        if log_format not in ("text", "json"):
            raise ValueError("log_format must be text or json")
        agent_mode = os.environ.get("PENTORA_AGENT_MODE", data.get("agent_mode", "disabled"))
        if agent_mode not in ("disabled", "artex"):
            raise ValueError("agent_mode must be disabled or artex")
        return cls(dsn, int(port), level, log_format, agent_mode)
