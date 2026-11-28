"""Request models for manually maintained assets and scope records."""

import re
from datetime import datetime
from ipaddress import ip_address, ip_network
from typing import Annotated, Literal

from psycopg.types.json import Jsonb

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from ...api import MAX_ID
from ..common import Description, Label, PositiveID, RequestBody, database_text

AssetType = Literal["root_domain", "subdomain", "ip", "app", "service", "endpoint"]
ScopeKind = Literal["domain", "ip", "cidr", "icp", "keyword"]


def indexed_identifier(value: str) -> str:
    database_text(value)
    if len(value.encode("utf-8")) > 2000:
        raise ValueError("identifier exceeds 2000 UTF-8 bytes")
    return value


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000), AfterValidator(indexed_identifier)]


def normalize_domain(value: str) -> str:
    domain = value.removesuffix(".").encode("idna").decode("ascii").lower()
    label_pattern = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(domain) > 253 or not all(re.fullmatch(label_pattern, part) for part in domain.split(".")):
        raise ValueError("invalid domain name")
    return domain


def normalize_ip(value: str) -> str:
    if "%" in value:
        raise ValueError("IP zone identifiers are unsupported")
    return str(ip_address(value))


Domain = Annotated[Identifier, AfterValidator(normalize_domain)]
IPAddress = Annotated[Identifier, AfterValidator(normalize_ip)]
MetadataList = Annotated[list[Identifier], Field(max_length=100)]


def normalize_network(value: str) -> str:
    if "/" not in value or "%" in value:
        raise ValueError("CIDR requires an address and prefix")
    return str(ip_network(value, strict=True))


class AssetDetails(RequestBody):
    domain: Domain | None = None
    root_domain: Domain | None = None
    ip: IPAddress | None = None
    c_segment: Annotated[Identifier, AfterValidator(normalize_network)] | None = None
    port: Annotated[int, Field(ge=1, le=65535)] | None = None
    icp: Label | None = None
    favicon_mmh3: Label | None = None
    open_ports: Annotated[list[dict], Field(max_length=100)] = Field(default_factory=list)
    auth: Annotated[list[dict], Field(max_length=100)] = Field(default_factory=list)
    params: Annotated[list[dict], Field(max_length=100)] = Field(default_factory=list)
    extra: dict = Field(default_factory=dict)
    bound_domains: Annotated[list[Domain], Field(max_length=100)] | None = None
    record_type: Label | None = None
    record_value: MetadataList | None = None
    bundle_id: Identifier | None = None
    app_name: Label | None = None
    category: Label | None = None
    app_description: Description | None = None
    app_icp: Label | None = None
    url: Identifier | None = None
    service_type: Literal["http", "other"] | None = None
    service_name: Label | None = None
    status_code: Annotated[int, Field(ge=100, le=599)] | None = None
    content_length: Annotated[int, Field(ge=0, le=MAX_ID)] | None = None
    page_title: Description | None = None
    technologies: MetadataList | None = None
    method: Label | None = None
    last_seen: datetime | None = None


class AssetWrite(AssetDetails):
    type: AssetType
    identifier: Identifier
    description: Description = ""
    company_id: PositiveID | None = None

    @model_validator(mode="after")
    def normalize_identifier(self):
        if self.type in ("root_domain", "subdomain"):
            self.identifier = normalize_domain(self.identifier)
        elif self.type == "ip":
            self.identifier = normalize_ip(self.identifier)
        if self.method is not None:
            self.method = self.method.upper()
        identity_fields = {}
        if self.type in ("root_domain", "subdomain"):
            identity_fields["domain"] = self.identifier
        if self.type == "root_domain":
            identity_fields["root_domain"] = self.identifier
        if self.type == "ip":
            identity_fields["ip"] = self.identifier

        for key, value in identity_fields.items():
            submitted = getattr(self, key)
            if submitted is not None and submitted != value:
                raise ValueError(f"{key} must match the asset identifier")
            setattr(self, key, value)
        return self

    def columns(self, *, reset_details=False):
        values = self.model_dump(exclude_unset=not reset_details)
        values.pop("identifier", None)
        values.pop("description", None)
        values["company_id"] = self.company_id
        for key in ("bound_domains", "technologies"):
            if key in values and values[key] is None:
                values[key] = []
        if values.get("last_seen") is None:
            values.pop("last_seen", None)
        for key in ("open_ports", "auth", "params"):
            if key in values:
                values[key] = [Jsonb(item) for item in values[key]]
        if "extra" in values:
            values["extra"] = Jsonb(values["extra"])
        return values


class AssetDelete(RequestBody):
    ids: Annotated[list[PositiveID], Field(min_length=1, max_length=500)]


class CompanyWrite(RequestBody):
    name: Label
    logo: Identifier | None = None


class RelationWrite(RequestBody):
    target_asset_id: PositiveID
    relation: Label


class ScopeWrite(RequestBody):
    kind: ScopeKind
    value: Identifier
    reason: Description = ""

    @model_validator(mode="after")
    def normalize_value(self):
        if self.kind == "domain":
            self.value = normalize_domain(self.value)
        elif self.kind == "ip":
            self.value = normalize_ip(self.value)
        elif self.kind == "cidr":
            self.value = normalize_network(self.value)
        else:
            self.value = self.value.casefold()
        return self


class AssetLinkWrite(RequestBody):
    source_summary: Label
