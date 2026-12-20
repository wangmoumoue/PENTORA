"""Request models for findings, evidence bindings and retests."""

from typing import Annotated, Literal

from pydantic import Field

from ..graphs.common import Description, Label, MAX_ID, PositiveID, RequestBody

FindingStatus = Literal[
    "pending", "in_progress", "unconfirmed", "confirmed", "resolved", "fixed",
    "false_positive", "ignored", "duplicate", "risk_accepted",
]
VerificationStatus = Literal[
    "unverified", "verified", "inconclusive", "false_positive", "blocked",
]
Severity = Literal["", "low", "medium", "high", "critical"]
SnapshotID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


Nonnegative = Annotated[int, Field(strict=True, ge=0, le=MAX_ID)]
Digest = Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")]
EvidenceURL = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"^https?://[^\s\x00]+$")]


class EvidenceWrite(RequestBody):
    source_traffic_id: Label
    captured_at: Nonnegative
    url: EvidenceURL
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"]
    status: Annotated[int, Field(strict=True, ge=100, le=599)]
    content_type: Description = ""
    req_head: Description = ""
    resp_head: Description = ""
    req_hash: Digest
    resp_hash: Digest
    req_len: Nonnegative
    resp_len: Nonnegative


class FindingWrite(RequestBody):
    vulnclass: Label
    name: Label
    severity: Severity = "low"
    summary: Description = ""
    evidence: Description = ""
    trigger: Description = ""
    confidence: Annotated[int, Field(ge=0, le=100)] = 0
    asset_ids: Annotated[list[PositiveID], Field(max_length=100)] = Field(default_factory=list)


class FindingUpdate(RequestBody):
    vulnclass: Label | None = None
    name: Label | None = None
    severity: Severity | None = None
    summary: Description | None = None
    evidence: Description | None = None
    trigger: Description | None = None
    confidence: Annotated[int, Field(ge=0, le=100)] | None = None
    report: Description | None = None
    status: FindingStatus | None = None
    verification_status: VerificationStatus | None = None
    verification_note: Description | None = None


class FindingVerification(RequestBody):
    decision: Literal["confirmed", "false_positive", "inconclusive"]
    reason: Annotated[Description, Field(min_length=1)]


class FindingEvidenceWrite(RequestBody):
    snapshot_id: SnapshotID
    role: Label = "supporting"
    note: Description = ""
    position: Annotated[int, Field(ge=0, le=10000)] | None = None


class FindingRetestWrite(RequestBody):
    status: Literal["pending", "running", "completed", "failed", "stopped"] = "completed"
    verdict: Literal["", "reproduced", "fixed", "inconclusive"] = "inconclusive"
    notes: Description = ""
    summary: Description = ""
    evidence: Description = ""
    error: Description = ""
