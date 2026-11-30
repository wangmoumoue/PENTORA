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
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"
    llm_timeout_seconds: int = 60
    llm_temperature: float = 0.2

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
        llm = data.get("llm", {})
        if not isinstance(llm, dict):
            raise ValueError("llm must be a JSON object")
        api_key = os.environ.get("PENTORA_LLM_API_KEY", llm.get("api_key", ""))
        base_url = os.environ.get("PENTORA_LLM_BASE_URL", llm.get("base_url", "https://api.deepseek.com"))
        model = os.environ.get("PENTORA_LLM_MODEL", llm.get("model", "deepseek-chat"))
        timeout = os.environ.get("PENTORA_LLM_TIMEOUT_SECONDS", llm.get("timeout_seconds", 60))
        temperature = os.environ.get("PENTORA_LLM_TEMPERATURE", llm.get("temperature", 0.2))
        if not isinstance(api_key, str) or not isinstance(base_url, str) or not isinstance(model, str):
            raise ValueError("llm api_key, base_url and model must be strings")
        try:
            timeout = int(timeout)
            temperature = float(temperature)
        except (TypeError, ValueError) as exc:
            raise ValueError("llm timeout and temperature must be numeric") from exc
        if timeout < 1 or timeout > 600:
            raise ValueError("llm timeout must be between 1 and 600 seconds")
        if not 0 <= temperature <= 2:
            raise ValueError("llm temperature must be between 0 and 2")
        return cls(
            dsn, int(port), level, log_format,
            api_key.strip(), base_url.strip().rstrip("/"), model.strip(), timeout, temperature,
        )
