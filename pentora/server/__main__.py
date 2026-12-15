"""Start the local PENTORA server."""

import uvicorn

from pentora.config import Settings
from pentora.server.logging import configure_logging
from pentora.server.app import create_app


def main():
    settings = Settings.load()
    configure_logging(settings.log_level, settings.log_format)
    uvicorn.run(
        create_app(settings),
        host="127.0.0.1",
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
