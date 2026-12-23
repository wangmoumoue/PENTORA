"""可信模板只允许单层命名替换。"""

from dataclasses import dataclass, field
from string import Formatter
from types import MappingProxyType

from pentora.llm import Message
from .models import CoreError


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    template_id: str
    version: str
    body: str = field(repr=False)
    role: str = "system"
    fields: dict = field(default_factory=dict)
    max_render_bytes: int = 4096

    def __post_init__(self):
        try:
            names = set()
            for _, key, spec, conv in Formatter().parse(self.body):
                if key is not None:
                    if not key.isidentifier() or spec or conv:
                        raise CoreError("template_error")
                    names.add(key)
            if (self.role not in ("system", "developer") or names != set(self.fields)
                    or any(t not in (str, int, bool) for t in self.fields.values())
                    or type(self.max_render_bytes) is not int or self.max_render_bytes <= 0):
                raise CoreError("template_error")
            object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        except (TypeError, ValueError):
            raise CoreError("template_error") from None

    def render(self, values):
        if (values.keys() != self.fields.keys()
                or any(type(values[k]) is not t for k, t in self.fields.items())):
            raise CoreError("template_error")
        try:
            text = self.body.format_map(values)
            if text.strip() and len(text.encode()) <= self.max_render_bytes:
                return Message(self.role, text)
        except ValueError:
            pass
        raise CoreError("template_error")
