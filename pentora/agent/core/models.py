"""公共契约。只有归属和已经终结的回合可以写入快照。"""

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from pentora.llm import CallContext, LLMResponse, Message, TokenUsage

Identifier = Annotated[str, Field(pattern=r'^[a-zA-Z0-9_.-]{1,128}$')]
Positive = Annotated[int, Field(gt=0, le=2**63 - 1)]
Count = Annotated[int, Field(ge=0, le=2**63 - 1)]


class CoreError(Exception):
    """仅携带受控错误码，禁止拼接正文。"""

    def __init__(self, code, original=None):
        self.code = code
        self.original = original
        super().__init__(code)


class SessionScope(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    namespace: Identifier
    owner_id: Identifier
    conversation_id: Identifier
    task_id: Positive
    exploration_id: Positive
    role: Literal["main", "goals", "planner", "worker"]
    run_id: Positive | None = None
    work_id: Positive | None = None
    segment: Count | None = None
    source: Literal["mock", "openai"] = "mock"
    template_id: Identifier
    template_version: Identifier

    @model_validator(mode="after")
    def check_role(self):
        main = self.role == "main"
        if ((self.run_id is None) != main or (self.segment is not None) != main
                or (self.work_id is not None) != (self.role == "worker")):
            raise ValueError("invalid scope")
        return self


class MockReceipt(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    call_id: Identifier
    name: Literal["document_lookup"]
    source: Literal["mock"]
    document_id: Identifier
    title_present: bool
    title_length: Count

    @model_validator(mode="after")
    def consistent(self):
        if self.title_present != bool(self.title_length):
            raise ValueError("invalid projection")
        return self

    @property
    def projection(self):
        return f"|mock|present={str(self.title_present).lower()}|length={self.title_length}"


class ToolAudit(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    call_id: Identifier
    name: Literal["document_lookup", "unknown"]
    start: Literal["started"] = "started"
    end: Literal["success", "denied", "failed", "cancelled"]
    elapsed_ms: Count
    error: Literal["tool_denied", "tool_failed", "cancelled"] | None = None


class TurnRecord(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    sequence: Positive
    request_id: Identifier
    turn_id: Identifier | None = None
    timestamp_ms: Count
    attempted: bool
    outcome: Literal[
        "success", "cancelled", "history_full", "turn_failed", "invalid_response", "truncated",
        "tool_denied", "tool_failed", "template_error", "capacity_error", "context_invalid",
        "context_too_large", "summary_error", "invalid_request", "wrong_loop", "closed",
        "authentication", "permission", "upstream",
        "duplicate_request", "timeout", "refused", "protocol", "response_too_large",
        "invalid_output", "invalid_schema", "rate_limited", "transport", "script_mismatch",
    ]
    source: Literal["mock", "openai"] = "mock"
    model: Annotated[str, Field(pattern=r'^[A-Za-z0-9_.:/-]{1,256}$')]
    profile_id: Positive | None = None
    template_version: Identifier
    usage: TokenUsage = TokenUsage()
    audit: ToolAudit | None = None
    input_bytes: Count = 0
    omitted_sequences: tuple[Positive, ...] = ()
    user_text: str | None = Field(default=None, repr=False)
    assistant_text: str | None = Field(default=None, repr=False)
    mock_projection: MockReceipt | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def check_record(self):
        if self.audit:
            expected = {"success": None, "denied": "tool_denied",
                        "failed": "tool_failed", "cancelled": "cancelled"}
            if (self.audit.error != expected[self.audit.end]
                    or (self.audit.end == "success" and self.audit.name != "document_lookup")):
                raise ValueError("invalid tool status")
        if any(n is not None and n > 2**63 - 1 for n in (
                self.usage.input_tokens, self.usage.output_tokens, self.usage.cache_read_tokens,
                self.usage.cache_write_tokens)):
            raise ValueError("invalid usage")
        if self.outcome == "success":
            if not self.attempted or not all(t and t.strip() for t in (self.user_text, self.assistant_text)):
                raise ValueError("incomplete turn")
            if self.audit and self.audit.end != "success":
                raise ValueError("invalid audit")
            if bool(self.audit) != bool(self.mock_projection) or (
                    self.audit and self.audit.call_id != self.mock_projection.call_id):
                raise ValueError("invalid projection")
        elif any(v is not None for v in (self.user_text, self.assistant_text, self.mock_projection)):
            raise ValueError("unexpected content")
        if not self.attempted and self.usage != TokenUsage():
            raise ValueError("unexpected usage")
        return self

    def messages(self):
        if self.outcome != "success":
            return ()
        extra = self.mock_projection.projection if self.mock_projection else ""
        return Message("user", self.user_text + extra), Message("assistant", self.assistant_text)


@dataclass(frozen=True, slots=True)
class MockCall:
    name: str
    arguments: dict = field(repr=False)

    def __post_init__(self):
        if (type(self.name) is not str or not isinstance(self.arguments, dict)
                or any(type(v) is not str for v in self.arguments.values())):
            raise CoreError("invalid_arguments")
        object.__setattr__(self, "arguments", MappingProxyType(dict(self.arguments)))


@dataclass(frozen=True, slots=True)
class TurnInput:
    text: str = field(repr=False)
    context: CallContext = field(default_factory=CallContext)
    template_vars: dict = field(default_factory=dict, repr=False)
    mock_call: MockCall | None = None
    output: type[BaseModel] | None = None
    max_output_tokens: int | None = None
    turn_id: str | None = None

    def __post_init__(self):
        if (not isinstance(self.text, str) or not self.text.strip()
                or not isinstance(self.context, CallContext)
                or not isinstance(self.template_vars, dict)
                or any(type(v) not in (str, int, bool) for v in self.template_vars.values())
                or (self.mock_call is not None and not isinstance(self.mock_call, MockCall))):
            raise CoreError("invalid_input")
        try:
            self.text.encode()
        except UnicodeError:
            raise CoreError("invalid_input") from None
        if self.turn_id is not None:
            CallContext(self.turn_id)
        object.__setattr__(self, "template_vars", MappingProxyType(dict(self.template_vars)))


@dataclass(frozen=True, slots=True)
class ContextStats:
    mode: str
    unit: str
    limit: int
    measured: int
    original_bytes: int
    used_bytes: int
    summary_bytes: int
    retained_sequences: tuple[int, ...]
    omitted_sequences: tuple[int, ...]
    covered: tuple[int, ...] = ()
    reason: str | None = None

    @property
    def degraded(self):
        return self.reason is not None


@dataclass(frozen=True, slots=True)
class ContextView:
    messages: tuple[Message, ...]
    stats: ContextStats


@dataclass(frozen=True, slots=True)
class TurnResult:
    conversation_id: str
    instance_id: str
    sequence: int
    request_id: str
    outcome: str
    revision: int | None
    response: LLMResponse | None = None
    receipt: MockReceipt | None = None
    context_stats: ContextStats | None = None
