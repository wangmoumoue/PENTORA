"""材料契约的纯内存校验，不涉及数据库或模型调用。"""

import asyncio

import pytest

from pentora.agent.materials import MaterialCase, MockData, MockTable, MockTool, WorkSpec
from pentora.agent.materials.rules import RuleError, evaluate, validate_answer


def _table():
    return MockTable("books", ("id", "title", "source"),
                     (("B1", "Analytic Geometry", "catalogue"),
                      ("B2", "Field Notes", ""),
                      ("B3", "Lab Almanac", "archive")))


def test_read_only_tool_scopes_pages_and_denies():
    data = MockData("library", "v1", (_table(),))
    tool = MockTool(data, work_id=1, tables=frozenset({"books"}), page_size=2)

    async def run():
        denied = await tool.read({"table": "assets", "page": 1})
        assert denied.status == "denied"
        page1 = await tool.read({"table": "books", "page": 1})
        page2 = await tool.read({"table": "books", "page": 2})
        assert page1.more is True and page2.more is False
        assert page2.rows == (("B3", "Lab Almanac", "archive"),)
        invalid = await tool.read({"table": "books", "page": 3})
        assert invalid.status == "invalid_arguments"

    asyncio.run(run())


def test_rules_recompute_and_reject_wrong_answer():
    data = MockData("library", "v1", (_table(),))
    spec = WorkSpec(goal_id=1, question="列出缺少来源说明的记录",
                    operation="missing_fields", table="books", fields=["source"])
    expected = evaluate(spec, data, {})
    assert expected == {"items": [{"record_id": "B2", "missing": ["source"]}]}
    assert validate_answer(spec, data, {}, expected)
    assert not validate_answer(spec, data, {}, {"items": []})


def test_unknown_column_is_rejected_before_execution():
    data = MockData("library", "v1", (_table(),))
    spec = WorkSpec(goal_id=1, question="bad", operation="missing_fields",
                    table="books", fields=["unknown"])
    with pytest.raises(RuleError):
        evaluate(spec, data, {})


def test_work_fingerprint_distinguishes_question():
    first = WorkSpec(goal_id=1, question="统计记录", operation="count_rows", table="books")
    second = WorkSpec(goal_id=1, question="复核记录", operation="count_rows", table="books")
    assert first.fingerprint != second.fingerprint


def test_work_spec_collections_are_immutable():
    spec = WorkSpec(goal_id=1, question="q", operation="missing_fields",
                    table="books", fields=["source"], result_ids=[3])
    assert spec.fields == ("source",)
    assert spec.result_ids == (3,)
    with pytest.raises(AttributeError):
        spec.fields.append("other")
    before = spec.fingerprint
    with pytest.raises(AttributeError):
        spec.result_ids.append(4)
    assert spec.fingerprint == before


def test_work_spec_rejects_string_collections():
    import pydantic
    with pytest.raises(pydantic.ValidationError):
        WorkSpec(goal_id=1, question="q", operation="count_rows", table="books", fields="source")


def test_required_results_are_deeply_frozen():
    from dataclasses import replace
    raw = {"goal_ordinal": 1, "acceptance_key": "abc"}
    data = MockData("x", "v1", (MockTable("t", ("a",), (("1",),)),))
    case = MaterialCase("c1", "v1", "g", "", (("s", "subdomain", "x.example.org"),),
                        (("deny", "d"),), data, required_results=(raw,))
    raw["acceptance_key"] = "changed"
    assert case.required_results[0]["acceptance_key"] == "abc"
    with pytest.raises(TypeError):
        case.required_results[0]["acceptance_key"] = "changed"
    copied = replace(case, description="new")
    assert copied.required_results == case.required_results
    assert copied.description == "new"
    with pytest.raises(ValueError):
        MaterialCase("c2", "v1", "g", "", (("s", "subdomain", "x.example.org"),),
                     (("deny", "d"),), data,
                     required_results=({"goal_ordinal": 1, "acceptance_key": "abc", "extra": []},))
