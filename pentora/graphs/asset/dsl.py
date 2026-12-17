"""Compile the ARTEX asset search language to a parameterized SQL predicate."""

import re
from dataclasses import dataclass

from pentora.server.api import MAX_ID

STRING_FIELDS = {
    field: field for field in (
        "domain", "root_domain", "ip", "url", "page_title", "icp", "service_name",
        "app_name", "bundle_id", "category", "app_icp", "method", "service_type", "record_type",
    )
}
STRING_FIELDS["title"] = "page_title"
ARRAY_FIELDS = {"tech": "technologies", "technology": "technologies", "technologies": "technologies"}
NUMERIC_FIELDS = {"port": "port", "status_code": "status_code", "status": "status_code"}
ID_FIELDS = {"task_id", "company_id"}
KNOWN_FIELDS = STRING_FIELDS.keys() | ARRAY_FIELDS.keys() | NUMERIC_FIELDS.keys() | ID_FIELDS
FULL_TEXT_FIELDS = (
    "domain", "root_domain", "ip", "url", "page_title", "icp", "service_name", "app_name", "app_description",
)
FIELD = re.compile(r"([a-zA-Z_]\w*)(==|!=|>=|<=|[=<>])", re.ASCII)
INTEGER = re.compile(r"[+-]?[0-9]+")
MAX_LENGTH = 4096
MAX_DEPTH = 32


@dataclass(frozen=True)
class Token:
    kind: str
    value: str = ""
    field: str = ""
    operator: str = "="


def read_value(text, start):
    if start < len(text) and text[start] == '"':
        end = text.find('"', start + 1)
        if end < 0:
            return text[start + 1:], len(text)
        return text[start + 1:end], end + 1
    end = start
    while end < len(text) and not text[end].isspace() and text[end] not in "()":
        end += 1
    return text[start:end], end


def tokenize(text):
    pos = 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        if text[pos] in "()":
            yield Token(text[pos])
            pos += 1
            continue
        match = FIELD.match(text, pos)
        if match and match[1].lower() in KNOWN_FIELDS:
            value, end = read_value(text, match.end())
            if end > match.end():
                yield Token("term", value, match[1].lower(), match[2])
                pos = end
                continue
        value, pos = read_value(text, pos)
        operator = value.upper()
        yield Token(operator) if operator in ("AND", "OR") else Token("term", value)
    yield Token("end")


class Compiler:
    def __init__(self, text):
        self.tokens = iter(tokenize(text))
        self.current = next(self.tokens)
        self.params = []
        self.task_ids = set()

    def consume(self):
        token = self.current
        self.current = next(self.tokens)
        return token

    def expression(self, depth=0):
        clauses = [self.conjunction(depth)]
        while self.current.kind == "OR":
            self.consume()
            clauses.append(self.conjunction(depth))
        return "(" + " OR ".join(clauses) + ")" if len(clauses) > 1 else clauses[0]

    def conjunction(self, depth):
        clauses = [self.atom(depth)]
        while self.current.kind == "AND":
            self.consume()
            clauses.append(self.atom(depth))
        return "(" + " AND ".join(clauses) + ")" if len(clauses) > 1 else clauses[0]

    def atom(self, depth):
        kind = self.current.kind
        if kind == "term":
            return self.leaf(self.consume())
        if kind == "end":
            raise ValueError("DSL syntax error: incomplete expression")
        if kind != "(":
            raise ValueError(f"DSL syntax error: unexpected token '{kind}'")
        if depth == MAX_DEPTH:
            raise ValueError("DSL syntax error: nested parentheses too deep")
        self.consume()
        clause = self.expression(depth + 1)
        if self.current.kind != ")":
            raise ValueError("DSL syntax error: missing closing parenthesis ')'")
        self.consume()
        return clause

    def bind(self, value):
        self.params.append(value)
        return "%s"

    def array_fuzzy(self, column, value):
        return f"EXISTS (SELECT 1 FROM unnest(a.{column}) AS item(value) WHERE item.value ILIKE {self.bind(value)})"

    def leaf(self, token):
        field, operator, value = token.field, token.operator, token.value
        if not field:
            pattern = f"%{value}%"
            clauses = [f"a.{column} ILIKE {self.bind(pattern)}" for column in FULL_TEXT_FIELDS]
            clauses.extend(self.array_fuzzy(column, pattern) for column in ("technologies", "bound_domains"))
            return "(" + " OR ".join(clauses) + ")"
        if field in ID_FIELDS or field in NUMERIC_FIELDS:
            return self.numeric(field, operator, value)
        if field in ARRAY_FIELDS:
            column = ARRAY_FIELDS[field]
            if operator == "=":
                return self.array_fuzzy(column, f"%{value}%")
            if operator in ("==", "!="):
                clause = f"{self.bind(value)} = ANY(a.{column})"
                return f"NOT ({clause})" if operator == "!=" else clause
            raise ValueError(f"array field {field} does not support operator {operator}")
        column = STRING_FIELDS[field]
        if operator == "=":
            return f"a.{column} ILIKE {self.bind('%' + value + '%')}"
        if operator == "==":
            return f"a.{column} = {self.bind(value)}"
        if operator == "!=":
            return f"(a.{column} IS NULL OR a.{column} NOT ILIKE {self.bind('%' + value + '%')})"
        raise ValueError(f"string field {field} does not support operator {operator}")

    def numeric(self, field, operator, value):
        if not INTEGER.fullmatch(value):
            raise ValueError("integer value required")
        number = int(value)
        if not -MAX_ID - 1 <= number <= MAX_ID:
            raise ValueError("integer value required")
        if field in ID_FIELDS and operator not in ("=", "==", "!="):
            raise ValueError(f"field {field} does not support operator {operator}")
        placeholder = self.bind(number)
        if field == "task_id":
            if number <= 0:
                raise ValueError("invalid task id")
            self.task_ids.add(number)
            clause = f"{placeholder} = ANY(a.task_ids)"
            return f"NOT ({clause})" if operator == "!=" else clause
        column = NUMERIC_FIELDS.get(field, field)
        comparison = {"==": "=", "!=": "IS DISTINCT FROM"}.get(operator, operator)
        return f"a.{column} {comparison} {placeholder}"


def compile_asset_dsl(text, *, task_ids=None):
    if not text.strip():
        return "TRUE", []
    if len(text.encode("utf-8")) > MAX_LENGTH:
        raise ValueError("DSL query is too long")
    if "\x00" in text:
        raise ValueError("DSL query contains a null character")
    compiler = Compiler(text)
    clause = compiler.expression()
    if compiler.current.kind != "end":
        raise ValueError(f"DSL syntax error: unexpected content '{compiler.current.kind}'")
    if task_ids is not None:
        task_ids.update(compiler.task_ids)
    return clause, compiler.params
