"""Static adapters for request-local computations."""

from hashlib import sha256
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..graphs.common import database_text
from .base import ToolAdapter
from .process import hash_with_sha256sum


class HashTextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, Field(max_length=65536)]


class HashTextOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    bytes: Annotated[int, Field(ge=0)]


def hash_text(data: HashTextInput) -> dict:
    content = database_text(data.text).encode("utf-8")
    return {"sha256": sha256(content).hexdigest(), "bytes": len(content)}


def hash_text_process(data: HashTextInput) -> dict:
    return hash_with_sha256sum(data.text)


OFFLINE_TOOLS = {
    "sha256_text": ToolAdapter(
        "计算所提供文本的 SHA-256 摘要。",
        HashTextInput,
        HashTextOutput,
        hash_text,
    ),
    "sha256_text_process": ToolAdapter(
        "使用本地 sha256sum 程序计算所提供文本的 SHA-256 摘要。",
        HashTextInput,
        HashTextOutput,
        hash_text_process,
    ),
}
