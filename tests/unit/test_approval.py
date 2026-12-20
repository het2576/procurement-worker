"""T3.4: §30.2 decision matrix, §30.5 validation order, corrections and information."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from procurement_worker.approval import (
    allowed_decisions,
    apply_corrections,
    validate_decision,
    validate_information,
)
from procurement_worker.config import ReviewerRegistry, RulesConfig
from procurement_worker.errors import DecisionRejectedError
from procurement_worker.models import ApprovalChoice, DataCorrection, ReconciliationStatus
from tests.support import FIXED_NOW, invoice_payload

REASON = "Checked with the warehouse team."


def packet(status: str = "DISCREPANCY", cycle: int = 1) -> dict[str, Any]:
    return {"review_cycle": cycle, "reconciliation_status": status}


def decide(
    rules: RulesConfig,
    reviewers: ReviewerRegistry,
    *,
    status: str = "DISCREPANCY",
    current: dict[str, Any] | None = None,
    **raw: Any,
) -> Any:
    body: dict[str, Any] = {
        "reviewer_id": "dev.reviewer",
        "decision": "APPROVE",
        "reason": REASON,
        "review_cycle": 1,
    }
    body.update(raw)
    return validate_decision(
        body,
        packet=packet(status),
        registry=reviewers,
        rules=rules,
        workflow_id="wf-test",
        now=FIXED_NOW,
        current_invoice=current,
    )


def code_of(fn: Any) -> str:
    with pytest.raises(DecisionRejectedError) as info:
        fn()
    return info.value.code


# ---- §30.2 -----------------------------------------------------------------------------

MATRIX = {
    "DISCREPANCY": {
        "APPROVE": "rs",
        "REJECT": "rs",
        "REQUEST_INFORMATION": "rs",
        "CORRECT_DATA": "s",
    },
    "BLOCKED": {"REJECT": "rs", "REQUEST_INFORMATION": "rs", "CORRECT_DATA": "s"},
    "INCOMPLETE_DATA": {"REJECT": "rs", "REQUEST_INFORMATION": "rs", "CORRECT_DATA": "s"},
    "PO_NOT_FOUND": {"REJECT": "rs", "REQUEST_INFORMATION": "rs", "CORRECT_DATA": "s"},
    "MATCHED": {},
    "INVALID_INPUT": {},
}
ROLE = {"r": "ap_reviewer", "s": "ap_supervisor"}


@pytest.mark.parametrize("status", list(MATRIX))
def test_allowed_decisions_match_the_matrix(status: str, rules: RulesConfig) -> None:
    got = {
        c.value: roles
        for c, roles in allowed_decisions(ReconciliationStatus(status), rules).items()
    }
    want = {c: [ROLE[x] for x in who] for c, who in MATRIX[status].items()}
    assert got == want


CASES = [
    # (reviewer, status, decision, expected code or None)
    ("dev.reviewer", "DISCREPANCY", "APPROVE", None),
    ("dev.reviewer", "DISCREPANCY", "REJECT", None),
    ("dev.reviewer", "DISCREPANCY", "REQUEST_INFORMATION", None),
    ("dev.reviewer", "BLOCKED", "APPROVE", "NOT_ALLOWED"),
    ("dev.reviewer", "INCOMPLETE_DATA", "APPROVE", "NOT_ALLOWED"),
    ("dev.reviewer", "PO_NOT_FOUND", "APPROVE", "NOT_ALLOWED"),
    ("dev.supervisor", "BLOCKED", "APPROVE", "NOT_ALLOWED"),
    ("dev.reviewer", "BLOCKED", "REJECT", None),
    ("dev.supervisor", "DISCREPANCY", "APPROVE", None),
]


@pytest.mark.parametrize(("who", "status", "choice", "code"), CASES)
def test_decision_matrix(
    who: str,
    status: str,
    choice: str,
    code: str | None,
    rules: RulesConfig,
    reviewers: ReviewerRegistry,
) -> None:
    def call() -> Any:
        return decide(rules, reviewers, reviewer_id=who, status=status, decision=choice)

    if code is None:
        decision = call()
        assert decision.decision is ApprovalChoice(choice)
        assert decision.created_at == FIXED_NOW
        assert decision.workflow_id == "wf-test"
    else:
        assert code_of(call) == code


def test_reviewer_may_not_correct_data(rules: RulesConfig, reviewers: ReviewerRegistry) -> None:
    corr = [{"field": "po_id", "new_value": "PO-502"}]
    assert (
        code_of(lambda: decide(rules, reviewers, decision="CORRECT_DATA", corrections=corr))
        == "NO_PERMISSION"
    )


def test_supervisor_may_correct_po_id_on_incomplete_data(
    rules: RulesConfig, reviewers: ReviewerRegistry
) -> None:
    decision = decide(
        rules,
        reviewers,
        reviewer_id="dev.supervisor",
        status="INCOMPLETE_DATA",
        decision="CORRECT_DATA",
        corrections=[{"field": "po_id", "new_value": " po-502 "}],
        current=invoice_payload(1024),
    )
    assert decision.corrections == [DataCorrection(field="po_id", new_value=" po-502 ")]


@pytest.mark.parametrize(
    ("corrections", "decision_name"),
    [
        ([{"field": "line_items[INV-L1].quantity", "new_value": "90"}], "CORRECT_DATA"),
        ([{"field": "total_amount", "new_value": "1"}], "CORRECT_DATA"),
        ([], "CORRECT_DATA"),
        ([{"field": "po_id", "new_value": "PO-502"}], "REJECT"),
        ([{"field": "po_id", "new_value": "bad value!"}], "CORRECT_DATA"),
        ([{"field": "po_id", "new_value": "PO-501"}], "CORRECT_DATA"),  # unchanged
        ([{"field": "line_items[NOPE].item_id", "new_value": "ITEM-1"}], "CORRECT_DATA"),
        (
            [{"field": "po_id", "new_value": "PO-502"}, {"field": "po_id", "new_value": "PO-503"}],
            "CORRECT_DATA",
        ),
    ],
)
def test_bad_corrections(
    corrections: list[dict[str, str]],
    decision_name: str,
    rules: RulesConfig,
    reviewers: ReviewerRegistry,
) -> None:
    assert (
        code_of(
            lambda: decide(
                rules,
                reviewers,
                reviewer_id="dev.supervisor",
                decision=decision_name,
                corrections=corrections,
                current=invoice_payload(1024),
            )
        )
        == "BAD_CORRECTION"
    )


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ({"reviewer_id": "system:digital-worker"}, "IMPERSONATION"),
        ({"reviewer_id": "System-x"}, "IMPERSONATION"),
        ({"reviewer_id": "dev.operator"}, "IMPERSONATION"),
        ({"reviewer_id": "dev.inactive"}, "UNKNOWN_REVIEWER"),
        ({"reviewer_id": "nobody"}, "UNKNOWN_REVIEWER"),
        ({"review_cycle": 2}, "STALE_CYCLE"),
        ({"reason": "short"}, "REASON_REQUIRED"),
        ({"reason": "   padded   "}, "REASON_REQUIRED"),
        ({"decision": "PAY_NOW"}, "SCHEMA"),
        ({"review_cycle": 0}, "SCHEMA"),
        ({"extra": 1}, "SCHEMA"),
    ],
)
def test_validation_codes(
    raw: dict[str, Any], code: str, rules: RulesConfig, reviewers: ReviewerRegistry
) -> None:
    assert code_of(lambda: decide(rules, reviewers, **raw)) == code


def test_checks_run_in_order(rules: RulesConfig, reviewers: ReviewerRegistry) -> None:
    # stale cycle beats impersonation; impersonation beats a short reason
    assert (
        code_of(lambda: decide(rules, reviewers, review_cycle=3, reviewer_id="system:llm"))
        == "STALE_CYCLE"
    )
    assert (
        code_of(lambda: decide(rules, reviewers, reviewer_id="system:llm", reason="x"))
        == "IMPERSONATION"
    )
    # not allowed for the status beats missing permission and short reason
    assert code_of(lambda: decide(rules, reviewers, status="BLOCKED", reason="x")) == "NOT_ALLOWED"


def test_client_cannot_choose_id_or_timestamp(
    rules: RulesConfig, reviewers: ReviewerRegistry
) -> None:
    assert code_of(lambda: decide(rules, reviewers, decision_id="mine")) == "SCHEMA"
    assert code_of(lambda: decide(rules, reviewers, created_at="2020-01-01T00:00:00Z")) == "SCHEMA"
    first = decide(rules, reviewers)
    second = decide(rules, reviewers)
    assert first.decision_id != second.decision_id


# ---- apply_corrections -----------------------------------------------------------------


def test_apply_corrections_returns_a_new_dict(rules: RulesConfig) -> None:
    raw = invoice_payload(1024)
    before = copy.deepcopy(raw)
    out = apply_corrections(
        raw,
        [
            DataCorrection(field="po_id", new_value="po-502"),
            DataCorrection(field="line_items[inv-l1].item_id", new_value="item-200"),
        ],
        rules,
    )
    assert raw == before
    assert out is not raw and out["line_items"] is not raw["line_items"]
    assert out["po_id"] == "PO-502"
    assert out["line_items"][0]["item_id"] == "ITEM-200"
    assert out["line_items"][0]["quantity"] == raw["line_items"][0]["quantity"]


def test_apply_corrections_rejects_unknown_lines_and_amounts(rules: RulesConfig) -> None:
    raw = invoice_payload(1024)
    for field in ("line_items[INV-L9].item_id", "line_items[INV-L1].quantity", "total_amount"):
        with pytest.raises(DecisionRejectedError) as info:
            apply_corrections(raw, [DataCorrection(field=field, new_value="X1")], rules)
        assert info.value.code == "BAD_CORRECTION"


# ---- validate_information ------------------------------------------------------------


def test_validate_information(reviewers: ReviewerRegistry) -> None:
    info = validate_information(
        {"actor_id": "dev.reviewer", "note": "  PO amended to 100 units.  "},
        registry=reviewers,
        now=FIXED_NOW,
    )
    assert info.actor_id == "dev.reviewer"
    assert info.note == "PO amended to 100 units."
    assert info.provided_at == FIXED_NOW


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ({"actor_id": "dev.inactive", "note": "hello there"}, "UNKNOWN_REVIEWER"),
        ({"actor_id": "system:llm", "note": "hello there"}, "IMPERSONATION"),
        ({"actor_id": "dev.operator", "note": "hello there"}, "IMPERSONATION"),
        ({"actor_id": "dev.reviewer", "note": "x"}, "SCHEMA"),
        ({"note": "hello there"}, "SCHEMA"),
    ],
)
def test_validate_information_rejects(
    raw: dict[str, Any], code: str, reviewers: ReviewerRegistry
) -> None:
    assert code_of(lambda: validate_information(raw, registry=reviewers, now=FIXED_NOW)) == code
