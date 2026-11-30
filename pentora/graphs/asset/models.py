"""Request models for manually maintained assets and scope records."""

import re
from datetime import datetime
from ipaddress import ip_address, ip_network
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

import publicsuffix2
from psycopg.types.json import Jsonb

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from ...api import MAX_ID
from ..common import Description, Label, PositiveID, RequestBody, database_text

AssetType = Literal[
    "root_domain", "subdomain", "ip", "cidr", "app", "service", "endpoint", "url",
]
ScopeKind = Literal["domain", "ip", "cidr", "url", "icp", "keyword"]

_UNSET = object()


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


def normalize_url(value: str) -> str:
    """Normalize an HTTP(S) URL without credentials or a fragment."""
    database_text(value)
    if any(char.isspace() for char in value):
        raise ValueError("url must not contain whitespace")
    if len(value.encode("utf-8")) > 2000:
        raise ValueError("url exceeds 2000 UTF-8 bytes")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https"):
        raise ValueError("url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain credentials")
    host = parts.hostname
    if not host or "%" in host:
        raise ValueError("url requires a valid host")
    try:
        address = ip_address(host)
    except ValueError:
        hostname = normalize_domain(host)
    else:
        hostname = str(address)
        if address.version == 6:
            hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("url contains an invalid port") from exc
    default_port = 80 if parts.scheme == "http" else 443
    netloc = hostname if port in (None, default_port) else f"{hostname}:{port}"
    path = parts.path or "/"
    normalized = urlunsplit((parts.scheme, netloc, path, parts.query, ""))
    if path == "/" and not parts.query:
        normalized = normalized.rstrip("/")
    return normalized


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
            if self.type == "subdomain":
                root = publicsuffix2.get_sld(self.identifier) or ""
                if "." not in root:
                    labels = self.identifier.split(".")
                    root = ".".join(labels[-2:]) if len(labels) >= 2 else self.identifier
                root = normalize_domain(root)
                if self.root_domain is not None and self.root_domain != root:
                    raise ValueError("root_domain must match the registrable domain")
                self.root_domain = root
        elif self.type == "ip":
            self.identifier = normalize_ip(self.identifier)
            address = ip_address(self.identifier)
            prefix = 24 if address.version == 4 else 48
            self.c_segment = str(ip_network(f"{self.identifier}/{prefix}", strict=False))
        elif self.type == "cidr":
            self.identifier = normalize_network(self.identifier)
            if self.c_segment is not None and self.c_segment != self.identifier:
                raise ValueError("c_segment must match the asset identifier")
            self.c_segment = self.identifier
        elif self.type == "url":
            self.identifier = normalize_url(self.identifier)
            if self.url is not None and normalize_url(self.url) != self.identifier:
                raise ValueError("url must match the asset identifier")
            self.url = self.identifier
            parts = urlsplit(self.identifier)
            host = parts.hostname
            try:
                address = ip_address(host)
            except (TypeError, ValueError):
                domain = normalize_domain(host)
                if self.domain is not None and self.domain != domain:
                    raise ValueError("domain must match the asset URL host")
                self.domain = domain
            else:
                address_text = str(address)
                if self.ip is not None and self.ip != address_text:
                    raise ValueError("ip must match the asset URL host")
                self.ip = address_text
            if parts.port is not None:
                if self.port is not None and self.port != parts.port:
                    raise ValueError("port must match the asset URL port")
                self.port = parts.port
        if self.method is not None:
            self.method = self.method.upper()

        identity_fields = {}
        if self.type in ("root_domain", "subdomain"):
            identity_fields["domain"] = self.identifier
        if self.type == "root_domain":
            identity_fields["root_domain"] = self.identifier
        if self.type == "ip":
            identity_fields["ip"] = self.identifier
        if self.type == "cidr":
            identity_fields["c_segment"] = self.identifier
        if self.type == "url":
            identity_fields["url"] = self.identifier

        for key, value in identity_fields.items():
            submitted = getattr(self, key)
            if submitted is not None and submitted != value:
                raise ValueError(f"{key} must match the asset identifier")
            setattr(self, key, value)
        return self

    def columns(self, *, reset_details=False, company_id=_UNSET, company_source=None):
        values = self.model_dump(exclude_unset=not reset_details)
        values.pop("identifier", None)
        values.pop("description", None)
        values.pop("company_id", None)
        if company_id is not _UNSET:
            values["company_id"] = company_id
        if company_source is not None:
            values["company_source"] = company_source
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
        elif self.kind == "url":
            self.value = normalize_url(self.value)
        else:
            self.value = self.value.casefold()
        return self


class AssetLinkWrite(RequestBody):
    source_summary: Label = ""
    source_node_id: PositiveID | None = None
