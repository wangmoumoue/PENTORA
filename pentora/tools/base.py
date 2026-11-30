"""Shared tool adapter types."""

from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import BaseModel

TargetKind = Literal["domain", "ip", "cidr", "url"]


@dataclass(frozen=True)
class Target:
    kind: TargetKind
    value: str


class ToolExecutionError(Exception):
    """A tool ran but could not produce a valid normalized observation."""


@dataclass(frozen=True)
class ToolAdapter:
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    run: Callable[[BaseModel], dict]
    category: Literal["offline", "collection", "security"] = "offline"
    targets: Callable[[BaseModel], list[Target]] | None = None
