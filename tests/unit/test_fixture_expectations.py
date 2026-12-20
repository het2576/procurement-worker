"""T1.7: every reconcilable fixture pair yields the expected status and discrepancies."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from procurement_worker.config import RulesConfig
from procurement_worker.reconciliation import reconcile
from tests.conftest import DATA
from tests.unit.helpers import invoice, po

EXPECTATIONS: dict[str, Any] = json.loads(
    (DATA / "fixture_expectations.json").read_text(encoding="utf-8")
)
# Workflow-level cases that cannot reach reconcile(): schema failures, invalid PO, missing PO.
WORKFLOW_LEVEL = {
    "invoice_1030.json",
    "invoice_1038.json",
    "invoice_1037.json",
    "invoice_1027.json",
}


@pytest.mark.parametrize("name", sorted(n for n in EXPECTATIONS if n not in WORKFLOW_LEVEL))
def test_fixture_expectation(name: str, rules: RulesConfig) -> None:
    exp = EXPECTATIONS[name]
    inv_no = name.removeprefix("invoice_").removesuffix(".json")
    po_no = exp["po"].removeprefix("po_").removesuffix(".json")
    res = reconcile(invoice(inv_no, rules), po(po_no, rules), rules)
    assert res.status.value == exp["status"]
    actual = [
        {
            "check_id": d.check_id.value,
            "scope": d.scope,
            "code": d.code.value,
            "difference": None if d.difference is None else str(d.difference),
        }
        for d in res.discrepancies
    ]
    expected = [{k: v for k, v in e.items() if k != "amount_impact"} for e in exp["discrepancies"]]
    assert actual == expected
    for d, e in zip(res.discrepancies, exp["discrepancies"], strict=True):
        if "amount_impact" in e:
            assert d.amount_impact == Decimal(e["amount_impact"])
