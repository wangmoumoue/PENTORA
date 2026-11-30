"""Static adapters for request-local computations."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..graphs.common import database_text
from .process import hash_with_sha256sum


class HashTextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, Field(max_length=65536)]


def hash_text(data: HashTextInput) -> dict:
    content = database_text(data.text).encode("utf-8")
    return {"sha256": sha256(content).hexdigest(), "bytes": len(content)}


def hash_text_process(data: HashTextInput) -> dict:
    return hash_with_sha256sum(data.text)


@dataclass(frozen=True)
class OfflineTool:
    description: str
    input_model: type[BaseModel]
    run: Callable[[BaseModel], dict]


OFFLINE_TOOLS = {
    "sha256_text": OfflineTool("Compute the SHA-256 digest of supplied text.", HashTextInput, hash_text),
    "sha256_text_process": OfflineTool(
        "Compute the SHA-256 digest of supplied text using the local sha256sum program.",
        HashTextInput,
        hash_text_process,
    ),
}
