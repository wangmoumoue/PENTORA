"""Request fields shared by both graph APIs."""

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
