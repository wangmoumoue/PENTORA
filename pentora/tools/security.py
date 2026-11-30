"""Low-impact security checks for local authorized lab targets."""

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

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..graphs.asset.models import normalize_domain, normalize_ip, normalize_url
from .base import Target, ToolAdapter, ToolExecutionError

_TITLE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_TAG = re.compile(r"(?s)<[^>]+>")
_SECURITY_HEADERS = (
    "content-security-policy",
    "strict-transport-security",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
    "permissions-policy",
)


class SecurityCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vulnclass: str
    name: str
    severity: Literal["low", "medium", "high", "critical"]
    summary: str
    trigger: str
    evidence: str
    confidence: Annotated[int, Field(ge=0, le=100)]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _url_input(value):
    return normalize_url(value)


def _fetch(url, timeout_ms, max_bytes, verify_tls):
    context = ssl.create_default_context() if verify_tls else ssl._create_unverified_context()
    opener = build_opener(HTTPHandler(), HTTPSHandler(context=context), _NoRedirect())
    request = Request(url, headers={"User-Agent": "PENTORA/0.1", "Accept": "*/*"})
    started = time.perf_counter()
    try:
        response = opener.open(request, timeout=timeout_ms / 1000)
    except HTTPError as exc:
        response = exc
    except (URLError, OSError, ssl.SSLError) as exc:
        raise ToolExecutionError(f"security check failed for {url}") from exc
    try:
        body = response.read(max_bytes)
        headers = {key.lower(): value for key, value in response.headers.items()}
        content_type = headers.get("content-type", "")
        charset = "utf-8"
        match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type)
        if match:
            charset = match.group(1)
        try:
            text = body.decode(charset, "replace")
        except LookupError:
            text = body.decode("utf-8", "replace")
        title = _TITLE.search(text)
        page_title = re.sub(r"\s+", " ", unescape(_TAG.sub(" ", title.group(1)))).strip() if title else ""
        return {
            "status_code": int(getattr(response, "status", response.code)),
            "reason": str(response.reason or ""),
            "headers": headers,
            "text": text,
            "page_title": page_title[:300],
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
    finally:
        response.close()


class WebSecurityHeadersInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    timeout_ms: Annotated[int, Field(ge=100, le=10000)] = 3000
    max_bytes: Annotated[int, Field(ge=1024, le=262144)] = 131072
    verify_tls: bool = True

    @field_validator("url")
    @classmethod
    def normalize_target(cls, value):
        return _url_input(value)


class WebSecurityHeadersOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    status_code: int
    missing_headers: list[str]
    present_headers: dict[str, str]
    server: str | None = None
    page_title: str = ""
    elapsed_ms: int = 0
    candidates: list[SecurityCandidate] = Field(default_factory=list)


def web_security_headers(data: WebSecurityHeadersInput) -> dict:
    response = _fetch(data.url, data.timeout_ms, data.max_bytes, data.verify_tls)
    headers = response["headers"]
    missing = [name for name in _SECURITY_HEADERS if name not in headers]
    present = {name: headers[name] for name in _SECURITY_HEADERS if name in headers}
    candidates = []
    if missing:
        candidates.append({
            "vulnclass": "security_misconfiguration",
            "name": "缺少 HTTP 安全响应头",
            "severity": "low",
            "summary": "目标响应缺少常见安全响应头：" + ", ".join(missing),
            "trigger": "GET " + data.url + " 后检查响应头",
            "evidence": "缺失响应头: " + ", ".join(missing),
            "confidence": 60,
        })
    return {
        "url": data.url,
        "status_code": response["status_code"],
        "missing_headers": missing,
        "present_headers": present,
        "server": headers.get("server"),
        "page_title": response["page_title"],
        "elapsed_ms": response["elapsed_ms"],
        "candidates": candidates,
    }


def security_headers_targets(data: WebSecurityHeadersInput):
    return [Target("url", data.url)]


class ServiceBaselineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    port: Annotated[int, Field(ge=1, le=65535)]
    timeout_ms: Annotated[int, Field(ge=100, le=10000)] = 2000

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value):
        try:
            return normalize_ip(value)
        except ValueError:
            return normalize_domain(value)


class ServiceBaselineOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    port: int
    reachable: bool
    banner: str | None = None
    elapsed_ms: int = 0
    candidates: list[SecurityCandidate] = Field(default_factory=list)


def service_baseline(data: ServiceBaselineInput) -> dict:
    started = time.perf_counter()
    banner = None
    try:
        with socket.create_connection((data.host, data.port), timeout=data.timeout_ms / 1000) as sock:
            sock.settimeout(min(1.0, data.timeout_ms / 1000))
            try:
                banner = sock.recv(1024).decode("utf-8", "replace").strip()[:500]
            except (socket.timeout, OSError):
                banner = None
    except (OSError, socket.timeout):
        return {
            "host": data.host, "port": data.port, "reachable": False,
            "banner": None, "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "candidates": [],
        }
    return {
        "host": data.host, "port": data.port, "reachable": True,
        "banner": banner, "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "candidates": [],
    }


def service_baseline_targets(data: ServiceBaselineInput):
    try:
        ip_address(data.host)
    except ValueError:
        return [Target("domain", data.host)]
    return [Target("ip", data.host)]


class LabCaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    case: Literal["security_headers", "directory_listing", "debug_page"]
    timeout_ms: Annotated[int, Field(ge=100, le=10000)] = 3000
    max_bytes: Annotated[int, Field(ge=1024, le=262144)] = 131072
    verify_tls: bool = True

    @field_validator("url")
    @classmethod
    def normalize_target(cls, value):
        return _url_input(value)


class LabCaseOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    case: str
    detected: bool
    status_code: int
    confidence: Annotated[int, Field(ge=0, le=100)]
    evidence: str
    candidates: list[SecurityCandidate] = Field(default_factory=list)


def lab_vulnerability_case(data: LabCaseInput) -> dict:
    response = _fetch(data.url, data.timeout_ms, data.max_bytes, data.verify_tls)
    text = response["text"]
    headers = response["headers"]
    candidates = []
    if data.case == "security_headers":
        missing = [name for name in _SECURITY_HEADERS if name not in headers]
        detected = bool(missing)
        confidence = 60 if detected else 0
        evidence = "缺失响应头: " + ", ".join(missing) if missing else "安全响应头完整"
        candidate = {
            "vulnclass": "security_misconfiguration",
            "name": "缺少 HTTP 安全响应头",
            "severity": "low",
            "summary": "目标响应缺少常见安全响应头",
            "trigger": "GET " + data.url + " 后检查响应头",
            "evidence": evidence,
            "confidence": confidence,
        }
    elif data.case == "directory_listing":
        detected = "directory listing for" in text.casefold() or "index of /" in text.casefold()
        confidence = 75 if detected else 0
        evidence = "响应页面包含目录列表特征" if detected else "未发现目录列表特征"
        candidate = {
            "vulnclass": "information_disclosure",
            "name": "Web 目录列表暴露",
            "severity": "medium",
            "summary": "目标响应页面呈现可浏览的目录列表",
            "trigger": "GET " + data.url + " 后检查页面标题/内容",
            "evidence": evidence,
            "confidence": confidence,
        }
    else:
        lowered = text.casefold()
        detected = any(marker in lowered for marker in ("werkzeug debugger", "traceback (most recent call last)", "debug mode"))
        confidence = 80 if detected else 0
        evidence = "响应页面包含调试/异常栈特征" if detected else "未发现调试页面特征"
        candidate = {
            "vulnclass": "debug_exposure",
            "name": "调试页面或异常栈暴露",
            "severity": "high",
            "summary": "目标响应可能暴露调试信息或异常栈",
            "trigger": "GET " + data.url + " 后检查页面内容",
            "evidence": evidence,
            "confidence": confidence,
        }
    if detected:
        candidates.append(candidate)
    return {
        "url": data.url,
        "case": data.case,
        "detected": detected,
        "status_code": response["status_code"],
        "confidence": confidence,
        "evidence": evidence,
        "candidates": candidates,
    }


def lab_case_targets(data: LabCaseInput):
    return [Target("url", data.url)]


SECURITY_TOOLS = {
    "web_security_headers": ToolAdapter(
        "检查 Web 响应中的常见安全响应头（只读 GET）。",
        WebSecurityHeadersInput,
        WebSecurityHeadersOutput,
        web_security_headers,
        category="security",
        targets=security_headers_targets,
    ),
    "service_baseline": ToolAdapter(
        "检查本地授权目标的 TCP 服务是否可达并读取有限 banner。",
        ServiceBaselineInput,
        ServiceBaselineOutput,
        service_baseline,
        category="security",
        targets=service_baseline_targets,
    ),
    "lab_vulnerability_case": ToolAdapter(
        "在本地授权靶场中执行只读的受控安全检查用例。",
        LabCaseInput,
        LabCaseOutput,
        lab_vulnerability_case,
        category="security",
        targets=lab_case_targets,
    ),
}
