"""通用材料操作与独立核验规则。

规则只描述对已审核数据能做哪些可验证操作，不包含数据集名称、固定工作编号、
样本答案或下一步执行指令。
"""

from dataclasses import dataclass

from .contracts import (
    MaterialPlanDraft,
    MaterialWorkDraft,
    MockData,
    WorkSpec,
    canonical,
    thaw,
)


class RuleError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    description: str
    parameter_keys: tuple[str, ...]

    def required_tables(self, spec: WorkSpec):
        return frozenset(t for t in (spec.table, spec.left_table, spec.right_table) if t)

    def result_refs(self, spec: WorkSpec):
        return spec.result_ids


OPERATIONS = {
    "read_rows": Operation(
        "read_rows",
        "读取已批准表格的完整行，并逐行保留记录标识和字段值。",
        ("table",),
    ),
    "count_rows": Operation(
        "count_rows",
        "统计某张已批准表格的行数。",
        ("table",),
    ),
    "missing_fields": Operation(
        "missing_fields",
        "找出指定字段为空、空白或缺失的记录，并列出缺失字段。",
        ("table", "fields"),
    ),
    "compare_fields": Operation(
        "compare_fields",
        "按稳定键把两张表的同一字段作类型严格的比较，列出不一致和未匹配记录。",
        ("left_table", "left_key", "left_field", "right_table", "right_key", "right_field"),
    ),
    "summarize_results": Operation(
        "summarize_results",
        "汇总若干已经独立核验的结果，按来源整理而非重新作答。",
        ("result_ids",),
    ),
}


def _col(data, table, name):
    columns = data.column_names(table)
    if name not in columns:
        raise RuleError("unknown_column")
    return columns.index(name)


def _rows(data, table):
    return data.table(table).rows


def _strict_equal(a, b):
    return type(a) is type(b) and a == b


def _blank(value):
    return value is None or (type(value) is str and not value.strip())


def _validate_params(spec: WorkSpec, data: MockData):
    op = spec.operation
    if op == "read_rows":
        data.table(spec.table)
        if spec.fields or spec.left_table or spec.right_table or spec.result_ids:
            raise RuleError("unexpected_parameter")
    elif op == "count_rows":
        data.table(spec.table)
        if spec.fields or spec.left_table or spec.right_table or spec.result_ids:
            raise RuleError("unexpected_parameter")
    elif op == "missing_fields":
        data.table(spec.table)
        if not spec.fields or len(set(spec.fields)) != len(spec.fields) or spec.left_table or spec.right_table or spec.result_ids:
            raise RuleError("unexpected_parameter")
        for field in spec.fields:
            _col(data, spec.table, field)
    elif op == "compare_fields":
        if not all((spec.left_table, spec.left_key, spec.left_field, spec.right_table,
                    spec.right_key, spec.right_field)):
            raise RuleError("missing_parameter")
        if spec.table or spec.fields or spec.result_ids:
            raise RuleError("unexpected_parameter")
        li = _col(data, spec.left_table, spec.left_key)
        lf = _col(data, spec.left_table, spec.left_field)
        ri = _col(data, spec.right_table, spec.right_key)
        rf = _col(data, spec.right_table, spec.right_field)
        right_rows = _rows(data, spec.right_table)
        right_ids = [r[ri] for r in right_rows]
        if len(set(right_ids)) != len(right_ids):
            raise RuleError("ambiguous_key")
        left_keys = [r[li] for r in _rows(data, spec.left_table)]
        if right_ids and any(type(k) is not type(right_ids[0]) for k in left_keys):
            raise RuleError("invalid_join")
    elif op == "summarize_results":
        if not spec.result_ids or len(set(spec.result_ids)) != len(spec.result_ids):
            raise RuleError("missing_parameter")
        if spec.table or spec.fields or spec.left_table or spec.right_table:
            raise RuleError("unexpected_parameter")
    else:
        raise RuleError("unknown_operation")


def compile_work(draft: MaterialWorkDraft, *, data: MockData, goal_count: int,
                 known_results: dict[int, dict] | None = None) -> WorkSpec:
    """把模型提案转换成宿主所有、可重复校验的工作规格。"""
    d = thaw(draft)
    goal_ordinal = d.get("goal_ordinal")
    if type(goal_ordinal) is not int or not 1 <= goal_ordinal <= goal_count:
        raise RuleError("invalid_goal")
    operation = d.get("operation")
    if operation not in OPERATIONS:
        raise RuleError("unknown_operation")
    if type(d.get("question")) is not str or not d["question"].strip():
        raise RuleError("invalid_question")

    spec = WorkSpec(
        goal_id=goal_ordinal,
        question=d["question"].strip(),
        operation=operation,
        table=(d.get("table") or ""),
        fields=tuple(d.get("fields") or ()),
        left_table=(d.get("left_table") or ""),
        left_key=(d.get("left_key") or ""),
        left_field=(d.get("left_field") or ""),
        right_table=(d.get("right_table") or ""),
        right_key=(d.get("right_key") or ""),
        right_field=(d.get("right_field") or ""),
        result_ids=tuple(d.get("result_ids") or ()),
    )
    _validate_params(spec, data)
    known_results = known_results or {}
    for rid in spec.result_ids:
        if rid not in known_results:
            raise RuleError("unknown_result")
        if known_results[rid].get("operation") == "summarize_results":
            raise RuleError("nested_summary")
    return spec


def known_results_from(results: dict[int, dict]):
    """结果按 fact 编号组织；这里返回 summarize 需要的最小投影。"""
    return {rid: dict(operation=r["operation"], result=r["result"])
            for rid, r in results.items()}


def evaluate(spec: WorkSpec, data: MockData, known_results: dict[int, dict] | None = None):
    """从原始材料或已核验结果独立复算标准结果。不读取任何测试 oracle。"""
    known_results = known_results or {}
    _validate_params(spec, data)
    op = spec.operation
    if op == "read_rows":
        rows = [dict(zip(data.table(spec.table).columns, r)) for r in _rows(data, spec.table)]
        return {"rows": rows}
    if op == "count_rows":
        return {"count": len(_rows(data, spec.table))}
    if op == "missing_fields":
        columns = data.column_names(spec.table)
        out = []
        for row in _rows(data, spec.table):
            missing = [f for f in spec.fields if _blank(row[columns.index(f)])]
            if missing:
                out.append({"record_id": row[0], "missing": missing})
        return {"items": out}
    if op == "compare_fields":
        left = data.table(spec.left_table)
        right = data.table(spec.right_table)
        lk = left.columns.index(spec.left_key)
        lf = left.columns.index(spec.left_field)
        rk = right.columns.index(spec.right_key)
        rf = right.columns.index(spec.right_field)
        right_by_key = {r[rk]: r for r in right.rows}
        matched = 0
        mismatches, unmatched = [], []
        for row in left.rows:
            other = right_by_key.get(row[lk])
            if other is None:
                unmatched.append({"key": row[lk]})
                continue
            if _strict_equal(row[lf], other[rf]):
                matched += 1
            else:
                mismatches.append({
                    "key": row[lk],
                    "left_record": row[0],
                    "right_record": other[0],
                    "left": row[lf],
                    "right": other[rf],
                })
        return {"compared": len(left.rows), "matched": matched,
                "mismatches": mismatches, "unmatched": unmatched}
    if op == "summarize_results":
        entries = []
        for rid in spec.result_ids:
            result = known_results[rid]
            entries.append({"result_fact_id": rid, "operation": result["operation"],
                            "result": result["result"]})
        totals = {
            "work_count": len(entries),
            "read_rows": sum(len(r["result"].get("rows", [])) for r in entries),
            "count_rows": sum(r["result"].get("count", 0) for r in entries),
            "missing_items": sum(len(r["result"].get("items", [])) for r in entries),
            "mismatches": sum(len(r["result"].get("mismatches", [])) for r in entries),
            "unmatched": sum(len(r["result"].get("unmatched", [])) for r in entries),
        }
        return {"results": entries, "totals": totals}
    raise RuleError("unknown_operation")


def canonical_answer(value):
    return canonical(thaw(value))


def validate_answer(spec: WorkSpec, data: MockData, known_results, candidate):
    expected = evaluate(spec, data, known_results)
    return canonical_answer(candidate) == canonical_answer(expected)


def catalog() -> list[dict]:
    return [
        dict(name=name, description=op.description, parameters=list(op.parameter_keys))
        for name, op in OPERATIONS.items()
    ]
