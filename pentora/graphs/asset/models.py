"""Request models for manually maintained assets and scope records."""

import re
from datetime import datetime
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

import publicsuffix2
from psycopg.types.json import Jsonb

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from pentora.server.api import MAX_ID
from ..common import Description, Label, PositiveID, RequestBody, database_text, validate_json

AssetType = Literal[
    "root_domain", "subdomain", "ip", "app", "service", "endpoint",
]
ScopeKind = Literal["domain", "root_domain", "subdomain", "ip", "cidr", "url", "icp", "keyword"]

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
    if all(label.isdigit() for label in domain.split(".")):
        raise ValueError("numeric address is not a domain")
    if len(domain) > 253 or not all(re.fullmatch(label_pattern, part) for part in domain.split(".")):
        raise ValueError("invalid domain name")
    return domain


def normalize_ip(value: str) -> str:
    if "%" in value:
        raise ValueError("IP zone identifiers are unsupported")
    try:
        return str(ip_address(value))
    except ValueError:
        raise ValueError("invalid IP address") from None


Domain = Annotated[Identifier, AfterValidator(normalize_domain)]
IPAddress = Annotated[Identifier, AfterValidator(normalize_ip)]
MetadataList = Annotated[list[Identifier], Field(max_length=100)]


def normalize_network(value: str) -> str:
    if "/" not in value or "%" in value:
        raise ValueError("CIDR requires an address and prefix")
    try:
        return str(ip_network(value, strict=True))
    except ValueError:
        raise ValueError("invalid CIDR") from None


def normalize_url(value: str) -> str:
    """Normalize an HTTP(S) URL without credentials or a fragment."""
    database_text(value)
    if any(char.isspace() or ord(char) < 32 for char in value):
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
    if port == 0 or parts.netloc.endswith(":"):
        raise ValueError("invalid URL port")
    default_port = 80 if parts.scheme == "http" else 443
    netloc = hostname if port in (None, default_port) else f"{hostname}:{port}"
    path = parts.path or "/"
    normalized = urlunsplit((parts.scheme, netloc, path, parts.query, ""))
    if path == "/" and not parts.query:
        normalized = normalized.rstrip("/")
    return normalized


def public_label(value: str) -> str:
    """普通视图不返回网址凭据、查询参数或片段，兼容历史数据。"""
    if not value:
        return value
    if "://" in value:
        value = value.split("?", 1)[0].split("#", 1)[0]
        value = re.sub(r"(://)[^/?#]*@", r"\1", value)
    if re.search(r"(?i)bearer\s+|(?:password|secret|token|api[_-]?key|密码|密钥)\s*[:=]", value):
        return "[redacted]"
    return value


def normalize_icp(value: str) -> str:
    """Fold case and drop every whitespace character, matching ARTEX ICP rules."""
    return "".join(value.split()).casefold()


def normalize_keyword(value: str) -> str:
    """Fold case and collapse whitespace, matching ARTEX keyword rules."""
    return " ".join(value.split()).casefold()


def host_network(value: str) -> str:
    """Render a bare IP as the single-host CIDR stored in task_scope.net."""
    address = ip_address(value)
    return f"{address}/{32 if address.version == 4 else 128}"


class AssetRecord(RequestBody):
    id: int
    type: AssetType
    task_ids: list[int]
    last_seen: datetime
    company_id: int | None = None
    domain: str | None = None
    root_domain: str | None = None
    ip: str | None = None
    c_segment: IPv4Network | IPv6Network | None = None
    port: int | None = None
    icp: str | None = None
    bound_domains: list[str] | None = None
    open_ports: list[dict] | None = None
    record_type: str | None = None
    record_value: list[str] | None = None
    bundle_id: str | None = None
    app_name: str | None = None
    category: str | None = None
    app_icp: str | None = None
    url: str | None = None
    service_type: Literal["http", "other"] | None = None
    service_name: str | None = None
    favicon_mmh3: str | None = None
    status_code: int | None = None
    content_length: int | None = None
    technologies: list[str] | None = None
    method: str | None = None
    task_source: str | None = None
    task_source_summary: str | None = None
    task_source_node_id: int | None = None

    @classmethod
    def from_row(cls, row):
        data = {
            key: row[key] for key in cls.model_fields
            if key in row and (key == "task_ids" or row[key] not in (None, "", [], {}))
        }
        for field, value in data.items():
            if isinstance(value, str):
                data[field] = public_label(value)
            elif field in ("record_value", "technologies", "bound_domains"):
                data[field] = [public_label(item) for item in value]
        if "open_ports" in data:
            data["open_ports"] = [
                {"port": item["port"], "service": public_label(item.get("service", ""))}
                for item in data["open_ports"] if isinstance(item, dict) and isinstance(item.get("port"), int)
                and isinstance(item.get("service", ""), str)
            ]
        return cls.model_validate(data).model_dump(mode="json", exclude_none=True)


class IntentAssetRecord(RequestBody):
    intent_id: int
    asset_id: int
    type: AssetType
    label: str
    source: str
    source_summary: str
    source_node_id: int | None = None
    source_task_id: int
    inherited: bool


class IntentAssetsResponse(RequestBody):
    assets: list[IntentAssetRecord]


class OpenPortWrite(RequestBody):
    port: Annotated[int, Field(strict=True, ge=1, le=65535)]
    service: Description = ""


class AssetDetails(RequestBody):
    domain: Domain | None = None
    root_domain: Domain | None = None
    ip: IPAddress | None = None
    c_segment: Annotated[Identifier, AfterValidator(normalize_network)] | None = None
    port: Annotated[int, Field(strict=True, ge=1, le=65535)] | None = None
    icp: Label | None = None
    favicon_mmh3: Label | None = None
    open_ports: Annotated[list[OpenPortWrite], Field(max_length=100)] = Field(default_factory=list)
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
    status_code: Annotated[int, Field(ge=-(2**31), le=2**31 - 1)] | None = None
    content_length: Annotated[int, Field(ge=-MAX_ID - 1, le=MAX_ID)] | None = None
    page_title: Description | None = None
    technologies: MetadataList | None = None
    method: Label | None = None
    last_seen: datetime | None = None


class AssetWrite(AssetDetails):
    type: AssetType
    identifier: Identifier | None = None
    description: Description = ""
    service_ip: IPAddress | None = None
    company_id: PositiveID | None = None

    @model_validator(mode="after")
    def normalize_identifier(self):
        for value in (self.extra, self.auth, self.params):
            validate_json(value)
        if self.type == "subdomain" and self.record_type:
            self.record_type = self.record_type.upper()
            if self.record_type in ("A", "AAAA"):
                version = 4 if self.record_type == "A" else 6
                for raw in self.record_value or []:
                    for part in raw.split(","):
                        if ip_address(normalize_ip(part.strip())).version != version:
                            raise ValueError("DNS address family mismatch")
        if self.identifier is None:
            self.identifier = {
                "root_domain": self.domain, "subdomain": self.domain, "ip": self.ip,
                "app": self.bundle_id or self.app_name, "service": self.url or self.service_name,
                "endpoint": self.url,
            }[self.type]
        if self.identifier is None:
            raise ValueError("asset identity fields are required")
        if self.type == "app":
            if not self.app_name:
                raise ValueError("app_name is required")
            if self.description and not self.app_description:
                self.app_description = self.description
        if self.type == "endpoint" or (self.type == "service" and self.url):
            if not self.url:
                raise ValueError("url is required")
            self.url = normalize_url(self.url)
            if self.service_ip is not None:
                self.ip = self.service_ip
            parts = urlsplit(self.url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
            if self.port is not None and self.port != port:
                raise ValueError("port conflicts with URL")
            self.port = port
            try:
                address = normalize_ip(parts.hostname)
            except ValueError:
                if self.domain and self.domain != parts.hostname:
                    raise ValueError("domain conflicts with URL")
                self.domain = parts.hostname
            else:
                if self.domain or self.root_domain or (self.ip and self.ip != address):
                    raise ValueError("IP conflicts with URL")
                self.domain = self.root_domain = None
                self.ip = address
            if self.type == "endpoint" and not self.method:
                raise ValueError("method is required")
            if self.type == "service":
                self.service_type = "http"
                self.service_name = parts.scheme.upper()
        elif self.type == "service":
            if not (self.domain or self.ip) or not self.port or not self.service_name:
                raise ValueError("domain or ip, port and service_name are required")
            self.service_type = "other"
            self.service_name = self.service_name.strip().lower()
        if self.type in ("service", "endpoint"):
            if self.domain:
                root = publicsuffix2.get_sld(self.domain, strict=True) or self.domain
                if self.root_domain and self.root_domain != root:
                    raise ValueError("root_domain conflicts with host")
                self.root_domain = root
            if self.ip:
                address = ip_address(self.ip)
                prefix = 24 if address.version == 4 else 48
                self.c_segment = str(ip_network(f"{address}/{prefix}", strict=False))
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
        if self.method is not None:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", self.method):
                raise ValueError("invalid HTTP method")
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

    def columns(self, *, reset_details=False, company_id=_UNSET, company_source=None):
        values = self.model_dump(exclude_unset=not reset_details)
        values.pop("identifier", None)
        values.pop("description", None)
        values.pop("service_ip", None)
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
        if "open_ports" in values:
            values["open_ports"] = [Jsonb(port.model_dump()) for port in self.open_ports]
        for key in ("auth", "params"):
            if key in values:
                values[key] = [Jsonb(item) for item in values[key]]
        if "extra" in values:
            values["extra"] = Jsonb(values["extra"])
        return values


class AssetBatch(RequestBody):
    task_id: PositiveID | None = None
    assets: list[dict]


class AssetDelete(RequestBody):
    ids: Annotated[list[PositiveID], Field(max_length=500)] = Field(default_factory=list)


class CompanyWrite(RequestBody):
    name: Label
    logo: Identifier | None = None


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
        elif self.kind in ("root_domain", "subdomain"):
            self.value = normalize_domain(self.value)
        elif self.kind == "icp":
            self.value = normalize_icp(self.value)
        else:
            self.value = normalize_keyword(self.value)
        return self


class TaskScopeWrite(RequestBody):
    kind: str
    value: Identifier
    reason: Description = ""


class CompanyScopeEntry(RequestBody):
    kind: str = ""
    value: Identifier


class CompanyScopeWrite(RequestBody):
    scope: Annotated[list[CompanyScopeEntry | Identifier], Field(max_length=500)] | None = None
    reason: Description = ""
    reset: bool = False
    # Legacy single-rule form; scope is the ARTEX contract.
    kind: str | None = None
    value: Identifier | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        if self.scope is None:
            if self.kind is not None and self.value is not None:
                self.scope = [CompanyScopeEntry(kind=self.kind, value=self.value)]
            else:
                self.scope = []
        return self

    def scope_inputs(self):
        for entry in self.scope or ():
            if isinstance(entry, str):
                yield "", entry
            else:
                yield entry.kind, entry.value


class AssetScopeEntry(RequestBody):
    kind: Literal["domain", "ip", "cidr", "icp", "keyword"]
    value: Identifier

    @model_validator(mode="after")
    def normalize_value(self):
        if self.kind == "domain":
            self.value = normalize_domain(self.value)
        elif self.kind == "ip":
            self.value = normalize_ip(self.value)
        elif self.kind == "cidr":
            self.value = normalize_network(self.value)
        elif self.kind == "icp":
            self.value = normalize_icp(self.value)
        else:
            self.value = normalize_keyword(self.value)
        return self


class AssetAttach(RequestBody):
    asset_ids: Annotated[list[PositiveID], Field(min_length=1, max_length=500)] | None = None
    source_summary: Label | None = None
    scope: Annotated[list[AssetScopeEntry | Identifier], Field(min_length=1, max_length=100)] | None = None

    @model_validator(mode="after")
    def validate_mode(self):
        if self.scope is not None:
            if self.asset_ids is not None:
                raise ValueError("scope and asset_ids cannot be submitted together")
        elif self.asset_ids is None or self.source_summary is None:
            raise ValueError("asset_ids and source_summary are required")
        return self

    def scope_entries(self):
        """Return one ``(asset, rule)`` pair per submitted scope entry.

        Domain and IP entries create or reuse a global asset; CIDR, ICP and
        keyword entries only write a task_scope rule. ARTEX applies the same
        split in RegisterTaskAssetScopes.
        """
        entries = []
        for index, entry in enumerate(self.scope or (), 1):
            try:
                if isinstance(entry, str):
                    try:
                        ip_address(entry)
                    except ValueError:
                        if "." not in entry or "/" in entry:
                            raise ValueError("expected a domain name or IP address")
                        asset = AssetWrite(type="root_domain", domain=entry)
                        rule = {"kind": "root_domain", "domain": asset.domain}
                    else:
                        asset = AssetWrite(type="ip", ip=entry)
                        rule = {"kind": "ip", "net": host_network(asset.ip)}
                elif entry.kind == "domain":
                    asset = AssetWrite(type="root_domain", domain=entry.value)
                    rule = {"kind": "root_domain", "domain": asset.domain}
                elif entry.kind == "ip":
                    asset = AssetWrite(type="ip", ip=entry.value)
                    rule = {"kind": "ip", "net": host_network(asset.ip)}
                elif entry.kind == "cidr":
                    asset, rule = None, {"kind": "cidr", "net": entry.value}
                else:
                    asset, rule = None, {"kind": entry.kind, "value": entry.value}
            except ValueError as exc:
                raise ValueError(f"scope entry {index}: expected a valid domain name or IP address") from exc
            entries.append((asset, rule))
        return entries
