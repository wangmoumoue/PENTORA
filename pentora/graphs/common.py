"""Request fields shared by both graph APIs."""

from math import isfinite
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from pentora.server.api import MAX_ID


def database_text(value: str) -> str:
    if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise ValueError("text must be valid Unicode without NUL characters")
    return value


PositiveID = Annotated[int, Field(strict=True, ge=1, le=MAX_ID)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200), AfterValidator(database_text)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000), AfterValidator(database_text)]


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def validate_json(value, depth=0):
    # PostgreSQL 的 JSONB 拒绝空字符、无效 Unicode 和非有限数值。
    if depth > 64:
        raise ValueError("JSON nesting too deep")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError("invalid JSON key")
            database_text(key)
            validate_json(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, depth + 1)
    elif isinstance(value, str):
        database_text(value)
    elif isinstance(value, float):
        if not isfinite(value):
            raise ValueError("invalid JSON number")
    elif value is not None and not isinstance(value, int):
        raise ValueError("invalid JSON value")
