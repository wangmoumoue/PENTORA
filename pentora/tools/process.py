"""Fixed local SHA-256 process adapter."""

import re
import subprocess

from ..graphs.common import database_text

COMMAND = ("/usr/bin/sha256sum", "--", "-")


class OfflineProcessError(Exception):
    """The built-in offline process did not return a valid result."""


def hash_with_sha256sum(text: str) -> dict:
    content = database_text(text).encode("utf-8")
    try:
        result = subprocess.run(
            COMMAND,
            input=content,
            capture_output=True,
            check=True,
            timeout=3,
            env={},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OfflineProcessError("local sha256sum is unavailable or failed") from exc

    match = re.fullmatch(rb"([a-f0-9]{64})  -\n", result.stdout)
    if match is None:
        raise OfflineProcessError("local sha256sum returned an invalid result")
    return {"sha256": match[1].decode("ascii"), "bytes": len(content)}
