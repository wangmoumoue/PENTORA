"""与 SDK、任务和会话无关的单次调用数据。"""

import json
from dataclasses import dataclass, field
from math import isfinite
from re import fullmatch
from types import MappingProxyType
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class TokenUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None

    def __post_init__(self):
        for value in (self.input_tokens, self.output_tokens, self.cache_read_tokens, self.cache_write_tokens):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid token count")


class LLMError(Exception):
    """仅传递安全错误码，不转发 SDK 异常、正文和请求头。"""

    def __init__(self, code, stage, request_id=None, usage=TokenUsage()):
        self.code = code
        self.stage = stage
        self.request_id = request_id
        self.usage = usage
        super().__init__(f"{stage}/{code}")


def _positive(value):
    return type(value) is int and value > 0


def _seconds(value):
    return type(value) in (int, float) and 0 < value < float("inf")


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    model: str
    profile_id: int | None = None
    max_in_flight: int = 2
    timeout_seconds: float = 30
    max_output_tokens: int = 2048
    max_response_bytes: int = 1048576

    def __post_init__(self):
        if (not isinstance(self.model, str) or not fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", self.model)
                or (self.profile_id is not None and not _positive(self.profile_id))
                or not all(map(_positive, (self.max_in_flight, self.max_output_tokens, self.max_response_bytes)))
                or not _seconds(self.timeout_seconds)):
            raise LLMError("invalid_config", "config")


@dataclass(frozen=True, slots=True)
class Message:
    role: Literal["system", "developer", "user", "assistant"]
    content: str = field(repr=False)

    def __post_init__(self):
        if (not isinstance(self.role, str) or self.role not in ("system", "developer", "user", "assistant")
                or not isinstance(self.content, str) or not self.content.strip()):
            raise LLMError("invalid_request", "message")


@dataclass(frozen=True, slots=True)
class LLMRequest:
    messages: tuple[Message, ...]
    max_output_tokens: int | None = None
    output: type[BaseModel] | None = None

    def __post_init__(self):
        if (not isinstance(self.messages, (list, tuple)) or not self.messages
                or not all(isinstance(m, Message) for m in self.messages)
                or (self.max_output_tokens is not None and not _positive(self.max_output_tokens))
                or (self.output is not None and
                    (not isinstance(self.output, type) or not issubclass(self.output, BaseModel)))):
            raise LLMError("invalid_request", "request")
        object.__setattr__(self, "messages", tuple(self.messages))


@dataclass(frozen=True, slots=True)
class CallContext:
    request_id: str = field(default_factory=lambda: uuid4().hex)
    deadline: float | None = None

    def __post_init__(self):
        if (not isinstance(self.request_id, str) or not fullmatch(r"[A-Za-z0-9_.-]{1,128}", self.request_id)
                or (self.deadline is not None and
                    (type(self.deadline) not in (int, float) or not isfinite(self.deadline)))):
            raise LLMError("invalid_request", "context")


@dataclass(frozen=True, slots=True)
class LLMResponse:
    request_id: str
    source: Literal["openai", "mock"]
    model: str
    profile_id: int | None
    text: str = field(repr=False)
    parsed: MappingProxyType | None = field(repr=False)
    finish_reason: Literal["stop", "length"]
    usage: TokenUsage
    elapsed_ms: int


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, float) and not isfinite(value):
        raise ValueError("non-finite number")
    return value


def validate_output(text, output):
    # 同时保留原文与经过本地严格校验的不可变投影。
    data = json.loads(text, object_pairs_hook=_object)
    if not isinstance(data, dict):
        raise ValueError("object required")
    _freeze(data)
    result = output.model_validate(data, strict=True)
    return _freeze(result.model_dump(mode="json", by_alias=True))
