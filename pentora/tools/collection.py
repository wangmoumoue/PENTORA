"""Local DNS, HTTP and lab-inventory collection adapters."""

import re
import socket
import ssl
import time
from html import unescape
from ipaddress import ip_address
from typing import Annotated, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..graphs.asset.models import AssetWrite, normalize_domain, normalize_ip, normalize_url
from .base import Target, ToolAdapter, ToolExecutionError

_TITLE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_TAG = re.compile(r"(?s)<[^>]+>")
_CHARSET = re.compile(r"charset=([A-Za-z0-9._-]+)", re.IGNORECASE)


class DnsLookupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: Annotated[str, Field(min_length=1, max_length=253)]

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value):
        try:
            return normalize_ip(value)
        except ValueError:
            return normalize_domain(value)


class DnsAddress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str
    family: Literal["IPv4", "IPv6"]


class DnsLookupOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    addresses: list[DnsAddress]


def dns_lookup(data: DnsLookupInput) -> dict:
    try:
        infos = socket.getaddrinfo(data.host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise ToolExecutionError(f"DNS lookup failed for {data.host}") from exc
    addresses = {}
    for info in infos:
        if info[0] == socket.AF_INET:
            family = "IPv4"
        elif info[0] == socket.AF_INET6:
            family = "IPv6"
        else:
            continue
        address = info[4][0]
        if "%" in address:
            continue
        addresses[address] = family
    return {
        "host": data.host,
        "addresses": [
            {"address": address, "family": family}
            for address, family in sorted(addresses.items())
        ],
    }


def dns_targets(data: DnsLookupInput) -> list[Target]:
    try:
        ip_address(data.host)
    except ValueError:
        return [Target("domain", data.host)]
    return [Target("ip", data.host)]


class HttpProbeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    method: Literal["GET", "HEAD"] = "GET"
    timeout_ms: Annotated[int, Field(ge=100, le=10000)] = 3000
    max_bytes: Annotated[int, Field(ge=1024, le=262144)] = 65536
    verify_tls: bool = True

    @field_validator("url")
    @classmethod
    def normalize_target(cls, value):
        return normalize_url(value)


class HttpProbeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested_url: str
    url: str
    status_code: Annotated[int, Field(ge=100, le=599)]
    reason: str = ""
    content_type: str = ""
    content_length: Annotated[int, Field(ge=0)] = 0
    page_title: str | None = None
    server: str | None = None
    location: str | None = None
    technologies: list[str] = Field(default_factory=list)
    truncated: bool = False
    elapsed_ms: Annotated[int, Field(ge=0)] = 0
    headers: dict[str, str] = Field(default_factory=dict)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _text_title(body, content_type):
    if not body:
        return None
    match = _CHARSET.search(content_type or "")
    charset = match[1] if match else "utf-8"
    try:
        text = body.decode(charset, "replace")
    except LookupError:
        text = body.decode("utf-8", "replace")
    title = _TITLE.search(text)
    if title is None:
        return None
    cleaned = re.sub(r"\s+", " ", unescape(_TAG.sub(" ", title[1]))).strip()
    return cleaned[:300] or None


def http_probe(data: HttpProbeInput) -> dict:
    context = ssl.create_default_context() if data.verify_tls else ssl._create_unverified_context()
    opener = build_opener(HTTPHandler(), HTTPSHandler(context=context), _NoRedirect())
    request = Request(
        data.url,
        method=data.method,
        headers={"User-Agent": "PENTORA/0.1", "Accept": "*/*"},
    )
    started = time.perf_counter()
    try:
        response = opener.open(request, timeout=data.timeout_ms / 1000)
    except HTTPError as exc:
        response = exc
    except (URLError, OSError, ssl.SSLError) as exc:
        raise ToolExecutionError(f"HTTP probe failed for {data.url}") from exc
    try:
        try:
            body = response.read(data.max_bytes + 1)
        except (OSError, ssl.SSLError) as exc:
            raise ToolExecutionError(f"HTTP probe failed while reading {data.url}") from exc
        truncated = len(body) > data.max_bytes
        body = body[:data.max_bytes]
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        headers = response.headers
        content_type = headers.get("Content-Type", "") or ""
        try:
            content_length = int(headers.get("Content-Length", ""))
        except (TypeError, ValueError):
            content_length = len(body)
        selected = {}
        for name in ("content-type", "server", "location", "content-length", "x-powered-by"):
            value = headers.get(name)
            if value:
                selected[name] = value
        server = headers.get("Server")
        powered = headers.get("X-Powered-By")
        technologies = [item[:200] for item in (server, powered) if item]
        return {
            "requested_url": data.url,
            "url": data.url,
            "status_code": int(getattr(response, "status", response.code)),
            "reason": str(response.reason or ""),
            "content_type": content_type,
            "content_length": max(content_length, 0),
            "page_title": _text_title(body, content_type),
            "server": server,
            "location": headers.get("Location"),
            "technologies": technologies,
            "truncated": truncated,
            "elapsed_ms": elapsed_ms,
            "headers": selected,
        }
    finally:
        response.close()


def http_targets(data: HttpProbeInput) -> list[Target]:
    return [Target("url", data.url)]


class LabInventoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Annotated[str, Field(min_length=1, max_length=200)] = "inline"
    assets: Annotated[list[dict], Field(min_length=1, max_length=500)]


class LabInventoryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    assets: list[AssetWrite]


def _lab_assets(data: LabInventoryInput) -> list[AssetWrite]:
    assets = []
    for index, item in enumerate(data.assets):
        if not isinstance(item, dict):
            raise ToolExecutionError(f"asset {index} must be a JSON object")
        payload = {key: value for key, value in item.items() if key != "attributes"}
        attributes = item.get("attributes")
        if attributes is not None:
            if not isinstance(attributes, dict):
                raise ToolExecutionError(f"asset {index} attributes must be a JSON object")
            payload.update(attributes)
        try:
            assets.append(AssetWrite.model_validate(payload))
        except ValidationError as exc:
            message = exc.errors()[0]["msg"] if exc.errors() else "invalid asset"
            raise ToolExecutionError(f"asset {index}: {message}") from exc
    return assets


def lab_inventory(data: LabInventoryInput) -> dict:
    assets = _lab_assets(data)
    return {
        "source": data.source,
        "assets": [asset.model_dump(mode="json") for asset in assets],
    }


def lab_targets(data: LabInventoryInput) -> list[Target]:
    targets = []
    for index, asset in enumerate(_lab_assets(data)):
        if asset.type == "url":
            targets.append(Target("url", asset.url))
        elif asset.type == "ip":
            targets.append(Target("ip", asset.ip))
        elif asset.type == "cidr":
            targets.append(Target("cidr", asset.c_segment))
        elif asset.type in ("root_domain", "subdomain"):
            targets.append(Target("domain", asset.domain))
        elif asset.url and asset.url.lower().startswith(("http://", "https://")):
            targets.append(Target("url", normalize_url(asset.url)))
        elif asset.domain:
            targets.append(Target("domain", asset.domain))
        elif asset.ip:
            targets.append(Target("ip", asset.ip))
        else:
            raise ToolExecutionError(f"asset {index} has no scope-checkable target")
    return targets


COLLECTION_TOOLS = {
    "dns_lookup": ToolAdapter(
        "使用本地解析器解析域名或 IP 地址。",
        DnsLookupInput,
        DnsLookupOutput,
        dns_lookup,
        category="collection",
        targets=dns_targets,
    ),
    "http_probe": ToolAdapter(
        "获取 HTTP(S) 基础响应元数据，不跟随重定向。",
        HttpProbeInput,
        HttpProbeOutput,
        http_probe,
        category="collection",
        targets=http_targets,
    ),
    "lab_inventory": ToolAdapter(
        "归一化本地靶场资产清单。",
        LabInventoryInput,
        LabInventoryOutput,
        lab_inventory,
        category="collection",
        targets=lab_targets,
    ),
}
