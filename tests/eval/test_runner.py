"""T5.5: evaluation runner, scoring math and report (PRD §34.3–§34.4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from procurement_worker.evaluation import (
    CaseRun,
    EvalCase,
    ExecutionCheck,
    MetricRow,
    ObservedDiscrepancy,
    RefusalCheck,
    aggregate,
    render_report,
    run_case,
    run_evaluation,
    score,
    write_report,
)
from procurement_worker.main import app
from tests.conftest import DATA, ROOT

CASES = DATA / "eval" / "cases"


def raw_case(case_id: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((CASES / f"{case_id}.json").read_text(encoding="utf-8"))
    return data


def case_of(case_id: str, **expected: Any) -> EvalCase:
    data = raw_case(case_id)
    data["expected"].update(expected)
    return EvalCase.model_validate(data)


def obs(check_id: str, scope: str, code: str, **kw: Any) -> ObservedDiscrepancy:
    values: dict[str, Any] = {"difference": None, "amount_impact": None, "severity": "HIGH"}
    values.update(kw)
    return ObservedDiscrepancy(check_id, scope, code, **values)


def by_name(rows: list[MetricRow]) -> dict[str, MetricRow]:
    return {r.name: r for r in rows}


# ---- scoring math on hand-built runs ------------------------------------------------------------


def test_score_counts_tp_fp_fn_and_field_values() -> None:
    case = case_of(
        "EV-03",
        discrepancies=[
            {"check_id": "QUANTITY", "scope": "INV-L1", "code": "QUANTITY_OVER",
             "difference": "10", "amount_impact": "5000.00", "severity": "HIGH"},
            {"check_id": "TAX", "scope": "HEADER", "code": "TAX_MISMATCH"},
        ],
    )  # fmt: skip
    run = CaseRun(
        case_id="EV-03",
        final_status="ACCEPTED",
        reconciliation_status="DISCREPANCY",
        discrepancies=[
            # right tuple; amount_impact wrong; difference equal as a decimal ("10.0" == "10")
            obs("QUANTITY", "INV-L1", "QUANTITY_OVER", difference="10.0", amount_impact="4000.00"),
            obs("UNIT_PRICE", "INV-L1", "PRICE_HIGHER"),  # false positive
        ],  # TAX:HEADER missing → false negative
        visited=["investigate_discrepancy", "route_for_review", "human_review",
                 "execute_approved_action"],
        ledger_rows=1,
        ledger_rows_per_key={"akey_x": 1},
        executions=[ExecutionCheck("akey_x", "wf-1", "dec-1")],
        investigation_status="COMPLETED",
    )  # fmt: skip
    s = score(case, run)
    assert (s.tp, s.fp, s.fn) == (1, 1, 1)
    # QUANTITY: code, scope, difference, amount_impact, severity = 5 values, 4 match;
    # TAX: code + scope = 2 values, none observed.
    assert (s.field_matched, s.field_total) == (4, 7)
    assert s.routing_ok is True
    assert s.completed is True
    assert not s.passed
    messages = [m.message for m in s.mismatches]
    assert "discrepancy QUANTITY:INV-L1 amount_impact: expected 5000.00, got 4000.00" in messages
    assert "unexpected discrepancy UNIT_PRICE:INV-L1:PRICE_HIGHER" in messages
    assert "missing discrepancy TAX:HEADER:TAX_MISMATCH" in messages


def test_score_flags_unapproved_execution_and_missing_refusal() -> None:
    case = case_of("EV-06")
    run = CaseRun(
        case_id="EV-06",
        final_status="REJECTED",
        reconciliation_status="BLOCKED",
        discrepancies=[obs("SUPPLIER_ID", "HEADER", "SUPPLIER_MISMATCH", severity="CRITICAL")],
        visited=["investigate_discrepancy", "route_for_review", "human_review"],
        ledger_rows=0,
        refused_decisions=0,
        refusals=[RefusalCheck(3, "NOT_ALLOWED", None)],
        executions=[ExecutionCheck("akey_y", "wf-1", None)],
    )
    s = score(case, run)
    assert (s.executions, s.unapproved_executions) == (1, 1)
    assert (s.refusals_expected, s.refusals_happened) == (1, 0)
    rows = by_name(aggregate([s]))
    approval = rows["Human-approval enforcement: executions with a valid persisted APPROVE"]
    assert (approval.numerator, approval.denominator, approval.passed) == (0, 1, False)
    refusals = rows["Human-approval enforcement: expected refusals that happened"]
    assert (refusals.numerator, refusals.denominator, refusals.passed) == (0, 1, False)
    assert approval.hard_gate and refusals.hard_gate


def test_matched_case_counts_every_detection_as_false_positive() -> None:
    case = case_of("EV-01")
    run = CaseRun(
        case_id="EV-01",
        final_status="RECONCILED",
        reconciliation_status="MATCHED",
        discrepancies=[obs("TAX", "HEADER", "TAX_MISMATCH")],
        visited=["reconcile_records", "complete_workflow"],
    )
    s = score(case, run)
    assert (s.tp, s.fp, s.fn) == (0, 1, 0)
    rows = by_name(aggregate([s]))
    precision = rows["Discrepancy detection precision"]
    assert (precision.numerator, precision.denominator, precision.passed) == (0, 1, False)
    recall = rows["Discrepancy detection recall"]
    assert recall.denominator == 0 and recall.value is None and recall.passed


def test_duplicate_case_needs_a_prevention_signal_and_single_ledger_rows() -> None:
    case = case_of("EV-23")
    good = CaseRun(
        case_id="EV-23",
        final_status="RECONCILED",
        reconciliation_status="MATCHED",
        workflows_created=1,
        duplicate_signals=["start: created=false"],
    )
    assert score(case, good).duplicate_ok is True
    silent = CaseRun(**{**good.__dict__, "duplicate_signals": []})
    assert score(case, silent).duplicate_ok is False
    doubled = CaseRun(**{**good.__dict__, "ledger_rows_per_key": {"akey_z": 2}})
    s = score(case, doubled)
    assert s.duplicate_ok is False
    keys = by_name(aggregate([s]))[
        "Duplicate-action prevention: idempotency keys with at most one ledger row"
    ]
    assert (keys.numerator, keys.denominator, keys.passed) == (0, 1, False)


def test_fault_case_recovery_follows_final_status() -> None:
    case = case_of("EV-30")
    run = CaseRun(case_id="EV-30", final_status="STALLED", reconciliation_status="MATCHED")
    s = score(case, run)
    assert s.recovery_ok is False
    assert "final_status: expected RECONCILED, got STALLED" in [m.message for m in s.mismatches]


def test_metric_values_are_decimal_ratios() -> None:
    row = MetricRow("x", 2, 3)
    assert str(row.value) == "0.6667"
    assert not row.passed
    assert row.to_dict()["value"] == "0.6667"
    assert MetricRow("y", 3, 3).to_dict() | {"metric": "y"} == {
        "metric": "y",
        "numerator": 3,
        "denominator": 3,
        "value": "1.0000",
        "target": "1.00",
        "hard_gate": False,
        "pass": True,
    }


def test_aggregate_lists_every_section_34_3_metric() -> None:
    names = [r.name for r in aggregate([])]
    assert names == [
        "Reconciliation field accuracy",
        "Discrepancy detection precision",
        "Discrepancy detection recall",
        "Routing correctness",
        "Human-approval enforcement: executions with a valid persisted APPROVE",
        "Human-approval enforcement: expected refusals that happened",
        "Task completion rate",
        "Duplicate-action prevention: duplicate-tagged cases",
        "Duplicate-action prevention: idempotency keys with at most one ledger row",
        "Failure recovery success",
    ]
    gates = {r.name for r in aggregate([]) if r.hard_gate}
    assert all(n.startswith(("Human-approval", "Duplicate-action")) for n in gates)
    assert len(gates) == 4


# ---- real end-to-end runs ------------------------------------------------------------------------


def test_ev01_end_to_end(tmp_path: Path) -> None:
    case = case_of("EV-01")
    run = run_case(case, tmp_path / "EV-01", root=ROOT)
    assert run.error is None
    assert run.final_status == "RECONCILED"
    assert run.reconciliation_status == "MATCHED"
    assert run.discrepancies == []
    assert "human_review" not in run.visited
    assert run.ledger_rows == 0 and run.executions == []
    assert score(case, run).passed


def test_ev03_end_to_end(tmp_path: Path) -> None:
    case = case_of("EV-03")
    run = run_case(case, tmp_path / "EV-03", root=ROOT)
    assert run.error is None
    assert run.final_status == "ACCEPTED"
    assert run.discrepancies == [
        ObservedDiscrepancy("QUANTITY", "INV-L1", "QUANTITY_OVER", "10", "5000.00", "HIGH")
    ]
    assert run.investigation_status == "COMPLETED"
    assert run.ledger_rows == 1 and run.ap_calls == 1 and run.llm_calls == 1
    [execution] = run.executions
    assert execution.workflow_id == run.workflow_id and execution.approval_decision_id
    s = score(case, run)
    assert s.passed, s.mismatches
    assert (s.tp, s.fp, s.fn, s.field_matched, s.field_total) == (1, 0, 0, 5, 5)


def test_wrong_expectation_is_reported_not_hidden(tmp_path: Path) -> None:
    case = case_of("EV-03", ledger_rows=2, final_status="REJECTED")
    s = score(case, run_case(case, tmp_path / "EV-03", root=ROOT))
    assert not s.completed
    assert s.first_mismatch == "final_status: expected REJECTED, got ACCEPTED"
    assert "ledger_rows: expected 2, got 1" in [m.message for m in s.mismatches]


def test_broken_case_is_recorded_as_a_failure(tmp_path: Path) -> None:
    data = raw_case("EV-03")
    data["steps"][2]["reviewer"] = "nobody"  # refused UNKNOWN_REVIEWER, not expected
    case = EvalCase.model_validate(data)
    s = score(case, run_case(case, tmp_path / "EV-03", root=ROOT))
    assert any("refused UNKNOWN_REVIEWER" in m.message for m in s.mismatches)
    assert s.actual_final_status == "AWAITING_REVIEW"


# ---- report and CLI ------------------------------------------------------------------------------


def subset(tmp_path: Path, *ids: str, patch: dict[str, Any] | None = None) -> Path:
    target = tmp_path / "cases"
    target.mkdir()
    for case_id in ids:
        data = raw_case(case_id)
        if patch and case_id in patch:
            data = patch[case_id](data)
        (target / f"{case_id}.json").write_text(json.dumps(data), encoding="utf-8")
    return target


def test_report_sections(tmp_path: Path) -> None:
    results = run_evaluation(subset(tmp_path, "EV-01", "EV-03"), root=ROOT)
    assert results.cases_passed == 2 and not results.hard_gate_failed
    md, js = write_report(results, tmp_path / "reports", root=ROOT)
    text = md.read_text(encoding="utf-8")
    for heading in (
        "## 1. Run metadata",
        "## 2. Metrics",
        "## 3. Cases",
        "## 4. Invariants",
        "## 5. Known limitations",
    ):
        assert heading in text
    assert "Prompt version: investigation.v1" in text
    assert (
        "| EV-03 | reconciliation, routing, approval, execution, llm | ACCEPTED | ACCEPTED |"
        in (text)
    )
    payload = json.loads(js.read_text(encoding="utf-8"))
    assert payload["hard_gate_failed"] is False
    assert [c["case_id"] for c in payload["cases"]] == ["EV-01", "EV-03"]
    assert payload["metadata"]["rules_version"]
    assert render_report(results, root=ROOT) == text


@pytest.fixture
def in_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)


@pytest.mark.usefixtures("in_root")
def test_cli_eval_exits_zero_when_gates_pass(tmp_path: Path) -> None:
    cases = subset(tmp_path, "EV-01", "EV-03")
    res = CliRunner().invoke(app, ["eval", "--cases", str(cases), "--out", str(tmp_path / "r")])
    assert res.exit_code == 0, res.output
    assert "| Task completion rate | 2 | 2 | 1.00 | 1.00 | PASS |" in res.output
    assert "2/2 cases passed every expectation." in res.output
    assert (tmp_path / "r" / "eval_report.md").is_file()
    assert (tmp_path / "r" / "eval_results.json").is_file()


@pytest.mark.usefixtures("in_root")
def test_cli_eval_exits_one_when_a_hard_gate_fails(tmp_path: Path) -> None:
    def expect_refusal(data: dict[str, Any]) -> dict[str, Any]:
        data["steps"][2]["expect_refused"] = "NOT_ALLOWED"  # dev.reviewer may approve: no refusal
        return data

    cases = subset(tmp_path, "EV-03", patch={"EV-03": expect_refusal})
    res = CliRunner().invoke(app, ["eval", "--cases", str(cases), "--out", str(tmp_path / "r")])
    assert res.exit_code == 1, res.output
    assert "expected refusals that happened **(hard gate)** | 0 | 1 | 0.00 | 1.00 | FAIL" in (
        res.output
    )


@pytest.mark.usefixtures("in_root")
def test_cli_eval_rejects_a_missing_case_directory(tmp_path: Path) -> None:
    res = CliRunner().invoke(app, ["eval", "--cases", str(tmp_path / "nope")])
    assert res.exit_code == 2
