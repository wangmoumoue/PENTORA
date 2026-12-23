import json

import pytest

from pentora.agent.planner.models import DocumentCatalog, PlanDraft, Snapshot, validate
from pentora.engine.models import PlanDecision
from pentora.llm.models import validate_output


def proposal(kind, *keys):
    items = DocumentCatalog().items
    return dict(decision=kind, items=[dict(key=k, ordinal=n, requires=list(item.requires))
                                     for k in keys for n, item in enumerate(items, 1) if k == item.key],
                wait_refs=["version"] if kind == "wait" else [],
                result_refs=[i.key for i in items] if kind == "finish" else [],
                reason_code=dict(dispatch="ready", wait="pending", review="uncertain", finish="complete")[kind])


@pytest.mark.parametrize("fault", ["extra", "bool", "ordinal", "duplicate", "fabricate", "finish", "wait"])
def test_p04_contract(fault):
    snapshot = Snapshot("x", ("", "", ""), False, 0, 0, "", 0, False, 0, 0)
    data = proposal("dispatch", "A1")
    if fault in ("finish", "wait"):
        data = proposal(fault)
    elif fault == "duplicate":
        data["items"] *= 2
    else:
        data["items"][0].update({"extra": dict(command="x"), "bool": dict(ordinal=True),
                                 "ordinal": dict(ordinal=2), "fabricate": dict(requires=["x"])}[fault])
    with pytest.raises(ValueError):
        validate(validate_output(json.dumps(data), PlanDraft), snapshot, DocumentCatalog())


def test_decision_shape():
    with pytest.raises(ValueError):
        PlanDecision("dispatch", 1, 1, 1, (1, 1))
    with pytest.raises(ValueError):
        PlanDecision("retry", 1, 1, 1)


def test_p05_projection():
    from pentora.agent.planner.prompt import message
    snapshot = Snapshot("sensitive_digest", ("", "", ""), False, 0, 0, "", 0, False, 0, 0)
    text = message(snapshot, DocumentCatalog(), {"x"*10000: 1}, 4096)
    assert "asset_counts" not in text and "sensitive_digest" not in text and "docs.example.org" not in text
    assert json.loads(text)["ready"] == ["A1", "B1"]
