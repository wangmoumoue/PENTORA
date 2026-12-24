"""Start the local PENTORA server."""

import uvicorn

from pentora.config import Settings
from pentora.server.logging import configure_logging
from pentora.server.app import create_app
from pentora.server.engine import default_artex_factory


def main():
    settings = Settings.load()
    configure_logging(settings.log_level, settings.log_format)
    factory = default_artex_factory() if settings.agent_mode == "artex" else None
    uvicorn.run(
        create_app(settings, goals_factory=factory),
        host="127.0.0.1",
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
