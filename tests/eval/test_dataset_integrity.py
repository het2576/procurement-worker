"""T5.4: the fixed evaluation dataset is well-formed and covers every metric (PRD §34).

`jsonschema` is not installed, so cases are validated with `evaluation.EvalCase`, a Pydantic
model mirroring data/eval/schema.json; the tests below keep the two in step.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from procurement_worker.evaluation import STEP_OPS, EvalCase, Expected, Setup, load_cases
from tests.conftest import DATA, POS, ROOT

CASES_DIR = DATA / "eval" / "cases"
SCHEMA: dict[str, Any] = json.loads((DATA / "eval" / "schema.json").read_text(encoding="utf-8"))
RAW = {
    p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(CASES_DIR.glob("EV-*.json"))
}


def test_thirty_two_sequential_unique_cases() -> None:
    ids = list(RAW)
    assert ids == [f"EV-{i:02d}" for i in range(1, 33)]
    assert all(RAW[i]["case_id"] == i for i in ids)
    assert len({c["intake_id"] for c in RAW.values()}) == 32


@pytest.mark.parametrize("case_id", list(RAW))
def test_case_validates(case_id: str) -> None:
    EvalCase.model_validate(RAW[case_id])


def test_load_cases() -> None:
    assert [c.case_id for c in load_cases(CASES_DIR)] == list(RAW)


def test_referenced_fixtures_exist() -> None:
    for case in load_cases(CASES_DIR):
        assert (ROOT / case.invoice).is_file(), case.case_id
        for step in case.steps:
            if step.op == "start" and step.invoice:
                assert (ROOT / step.invoice).is_file(), case.case_id
            if step.op == "edit_po":
                assert (POS / step.file).is_file(), case.case_id


def test_schema_and_model_agree() -> None:
    assert SCHEMA["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    props = SCHEMA["properties"]
    assert set(props) == set(EvalCase.model_fields)
    assert set(SCHEMA["required"]) == {
        n for n, f in EvalCase.model_fields.items() if f.is_required()
    }
    assert set(props["setup"]["properties"]) == set(Setup.model_fields)
    assert set(props["expected"]["properties"]) == set(Expected.model_fields)
    assert set(props["tags"]["items"]["enum"]) == set(
        EvalCase.model_fields["tags"].annotation.__args__[0].__args__
    )  # type: ignore[union-attr]
    ops = [
        d["properties"]["op"]["const"] for k, d in SCHEMA["$defs"].items() if k.startswith("step_")
    ]
    assert sorted(ops) == sorted(STEP_OPS)


def test_every_metric_is_exercised() -> None:
    """Each §34.3 metric has at least one case contributing to its denominator."""
    cases = load_cases(CASES_DIR)
    discs = [d for c in cases for d in c.expected.discrepancies]
    coverage = {
        "reconciliation_field_accuracy": any(
            d.difference is not None and d.amount_impact is not None and d.severity is not None
            for d in discs
        ),
        "detection_true_positives": any(c.expected.discrepancies for c in cases),
        "detection_false_positive_traps": any(
            "reconciliation" in c.tags and not c.expected.discrepancies for c in cases
        ),
        "routing_correctness": any(
            c.expected.route_includes or c.expected.route_excludes for c in cases
        ),
        "approval_enforcement_executions": any(
            "approval" in c.tags and (c.expected.ledger_rows or 0) > 0 for c in cases
        ),
        "approval_enforcement_refusals": any(
            s.op == "decide" and s.expect_refused for c in cases for s in c.steps
        ),
        "task_completion": len(cases) == 32,
        "duplicate_prevention": any("duplicate" in c.tags for c in cases),
        "failure_recovery": any("fault" in c.tags for c in cases),
    }
    missing = [name for name, ok in coverage.items() if not ok]
    assert not missing, missing


def test_expected_values_are_strings_not_floats() -> None:
    for case_id, raw in RAW.items():
        for d in raw["expected"]["discrepancies"]:
            for key in ("difference", "amount_impact"):
                assert key not in d or isinstance(d[key], str), (case_id, key)
