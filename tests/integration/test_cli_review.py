"""T6.2: interactive `review` and `inspect` CLI commands."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from procurement_worker.main import app
from procurement_worker.service import workflow_id_for
from tests.conftest import INVOICES, POS, REVIEWERS_PATH, RULES_PATH

REASON = "Warehouse confirmed the extra 10 units."


def env(tmp_path: Path) -> dict[str, str]:
    return {
        "PW_WORKER_DB_PATH": str(tmp_path / "worker.sqlite3"),
        "PW_CHECKPOINT_DB_PATH": str(tmp_path / "checkpoints.sqlite3"),
        "PW_PO_DIRECTORY": str(POS),
        "PW_RULES_PATH": str(RULES_PATH),
        "PW_REVIEWERS_PATH": str(REVIEWERS_PATH),
        "PW_INVESTIGATION_ENABLED": "false",
        "PW_LLM_PROVIDER": "fake",
        "PW_LOG_LEVEL": "WARNING",
    }


def started(runner: CliRunner, e: dict[str, str], name: int) -> str:
    intake = f"cli-{name}"
    invoice = str(INVOICES / f"invoice_{name}.json")
    res = runner.invoke(app, ["run", "--invoice", invoice, "--intake-id", intake], env=e)
    assert res.exit_code == 0, res.output
    return workflow_id_for(intake)


def test_review_approves_1024(tmp_path: Path) -> None:
    runner, e = CliRunner(), env(tmp_path)
    wid = started(runner, e, 1024)
    res = runner.invoke(
        app, ["review", wid, "--reviewer", "dev.reviewer"], input=f"approve\n{REASON}\ny\n", env=e
    )
    assert res.exit_code == 0, res.output
    assert "REVIEW REQUIRED" in res.output
    assert "Decisions you may take: approve, reject, request_information" in res.output
    assert "Workflow status: ACCEPTED" in res.output
    assert "Simulated action (not a payment): EXECUTED" in res.output


def test_review_on_blocked_1026_is_refused_with_reason(tmp_path: Path) -> None:
    runner, e = CliRunner(), env(tmp_path)
    wid = started(runner, e, 1026)
    res = runner.invoke(
        app, ["review", wid, "--reviewer", "dev.reviewer"], input=f"approve\n{REASON}\ny\n", env=e
    )
    assert res.exit_code == 2
    assert "Decisions you may take: reject, request_information" in res.output
    assert "Refused (NOT_ALLOWED):" in res.output
    assert "BLOCKED" in res.output.split("Refused (NOT_ALLOWED):", 1)[1]
    status = runner.invoke(app, ["status", wid], env=e)
    assert "AWAITING_REVIEW" in status.output


def test_review_cancel_submits_nothing(tmp_path: Path) -> None:
    runner, e = CliRunner(), env(tmp_path)
    wid = started(runner, e, 1024)
    res = runner.invoke(
        app, ["review", wid, "--reviewer", "dev.reviewer"], input=f"reject\n{REASON}\nn\n", env=e
    )
    assert res.exit_code == 0 and "Nothing submitted." in res.output
    assert "AWAITING_REVIEW" in runner.invoke(app, ["status", wid], env=e).output


def test_review_supervisor_corrects_data(tmp_path: Path) -> None:
    runner, e = CliRunner(), env(tmp_path)
    wid = started(runner, e, 1029)  # missing item ID
    keys = "correct_data\nItem ID confirmed from the delivery note.\n"
    keys += "line_items[INV-L1].item_id=ITEM-100\n\ny\n"
    res = runner.invoke(app, ["review", wid, "--reviewer", "dev.supervisor"], input=keys, env=e)
    assert res.exit_code == 0, res.output
    assert "Workflow status: RECONCILED" in res.output


def test_review_of_a_case_not_awaiting_review(tmp_path: Path) -> None:
    runner, e = CliRunner(), env(tmp_path)
    wid = started(runner, e, 1040)
    res = runner.invoke(app, ["review", wid, "--reviewer", "dev.reviewer"], env=e)
    assert res.exit_code == 2 and "not awaiting review" in res.output


def test_inspect_answers_the_questions(tmp_path: Path) -> None:
    runner, e = CliRunner(), env(tmp_path)
    wid = started(runner, e, 1024)
    runner.invoke(
        app, ["review", wid, "--reviewer", "dev.reviewer"], input=f"approve\n{REASON}\ny\n", env=e
    )
    res = runner.invoke(app, ["inspect", wid], env=e)
    assert res.exit_code == 0, res.output
    assert "Questions (PRD §16)" in res.output
    assert "9. What is the current status and next required step?" in res.output
    assert "Status ACCEPTED" in res.output
    assert runner.invoke(app, ["inspect", "wf-nope"], env=e).exit_code == 2
