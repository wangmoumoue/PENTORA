"""会话内存只保留确认记录，计量从明细重算。"""

from dataclasses import dataclass

from pentora.llm import TokenUsage
from .models import TurnRecord


@dataclass(frozen=True, slots=True)
class Total:
    known_sum: int
    missing_count: int


@dataclass(frozen=True, slots=True)
class Usage:
    input: Total
    output: Total
    cache_read: Total
    cache_write: Total


def usage_tracker(records):
    rows = [r.usage for r in records if r.attempted]

    def total(name):
        values = [getattr(row, name) for row in rows]
        return Total(sum(v for v in values if v is not None), values.count(None))

    return Usage(*(total(name) for name in ("input_tokens", "output_tokens",
                                            "cache_read_tokens", "cache_write_tokens")))


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    state: str
    run_accepted: int
    record_count: int
    append_blocked: bool
    completed: int
    attempts: int
    revision: int | None
    usage: Usage
    error: str | None
    pending_usage: TokenUsage | None


def history(records: tuple[TurnRecord, ...]):
    return tuple(message for row in records for message in row.messages())
