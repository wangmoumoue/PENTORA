"""只读合成文档目录。调用由上层明确传入，模型不能选择工具。"""

from dataclasses import dataclass, field
from time import monotonic
from types import MappingProxyType
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from .models import CoreError, Identifier, MockReceipt, SessionScope, ToolAudit


class Lookup(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    document_id: Identifier


@dataclass(frozen=True, slots=True)
class MockTool:
    fixtures: dict = field(repr=False)
    name: str = "document_lookup"
    description: str = "返回本地合成文档的标题存在性和字符数"
    input_type = Lookup
    result_type = MockReceipt

    def __post_init__(self):
        if self.name != "document_lookup" or any(
                type(k) is not str or type(v) is not str for k, v in self.fixtures.items()):
            raise CoreError("invalid_tool")
        object.__setattr__(self, "fixtures", MappingProxyType(dict(self.fixtures)))


def catalog(tools):
    result = {}
    for tool in tools:
        if type(tool) is not MockTool or tool.name in result:
            raise CoreError("invalid_tool")
        result[tool.name] = tool
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True)
class Permission:
    scope: SessionScope
    allowed_names: frozenset[str] = frozenset()
    allowed_documents: frozenset[str] = frozenset()

    def __post_init__(self):
        for key in ("allowed_names", "allowed_documents"):
            values = getattr(self, key)
            if not isinstance(values, (set, frozenset)) or any(type(v) is not str for v in values):
                raise CoreError("invalid_permission")
            object.__setattr__(self, key, frozenset(values))

    def allows(self, scope, name, document):
        return self.scope == scope and name in self.allowed_names and document in self.allowed_documents


def declarations(tools, permission, scope):
    return tuple((name, tool.description, tool.input_type, tool.result_type)
                 for name, tool in tools.items()
                 if permission.scope == scope and name in permission.allowed_names)


def lookup(tools, permission, scope, call):
    start = monotonic()
    key = uuid4().hex
    name = call.name if call.name in tools else "unknown"
    receipt, status, error = None, "denied", "tool_denied"
    try:
        args = Lookup.model_validate(dict(call.arguments))
        doc = args.document_id
        if name in tools and permission.allows(scope, name, doc) and doc in tools[name].fixtures:
            title = tools[name].fixtures[doc]
            receipt = MockReceipt(call_id=key, document_id=doc, name=name, source="mock",
                                  title_present=bool(title), title_length=len(title))
            status, error = "success", None
    except ValidationError:
        status, error = "failed", "tool_failed"
    audit = ToolAudit(call_id=key, name=name, end=status, error=error,
                      elapsed_ms=int((monotonic() - start) * 1000))
    return receipt, audit
