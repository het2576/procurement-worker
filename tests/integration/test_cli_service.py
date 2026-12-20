"""T3.3: the run / status / events CLI commands on top of WorkflowService."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from procurement_worker.main import app
from procurement_worker.service import workflow_id_for
from tests.conftest import INVOICES, POS, REVIEWERS_PATH, RULES_PATH


def env(tmp_path: Path) -> dict[str, str]:
    return {
        "PW_WORKER_DB_PATH": str(tmp_path / "worker.sqlite3"),
        "PW_CHECKPOINT_DB_PATH": str(tmp_path / "checkpoints.sqlite3"),
        "PW_PO_DIRECTORY": str(POS),
        "PW_RULES_PATH": str(RULES_PATH),
        "PW_REVIEWERS_PATH": str(REVIEWERS_PATH),
        "PW_INVESTIGATION_ENABLED": "false",
        "PW_LLM_PROVIDER": "fake",
    }


def test_run_status_events_round_trip(tmp_path: Path) -> None:
    runner = CliRunner()
    e = env(tmp_path)
    invoice = str(INVOICES / "invoice_1024.json")
    first = runner.invoke(app, ["run", "--invoice", invoice, "--intake-id", "cli-t"], env=e)
    assert first.exit_code == 0, first.output
    assert "AWAITING_REVIEW" in first.output
    assert "QUANTITY_OVER" in first.output

    again = runner.invoke(app, ["run", "--invoice", invoice, "--intake-id", "cli-t"], env=e)
    assert "already received" in again.output

    wid = workflow_id_for("cli-t")
    status = runner.invoke(app, ["status", wid], env=e)
    assert status.exit_code == 0 and "DISCREPANCY" in status.output

    trail = runner.invoke(app, ["events", wid, "--json"], env=e)
    assert trail.exit_code == 0
    lines = trail.output.strip().splitlines()
    assert '"workflow_started"' in "".join(lines)
    assert sum('"duplicate_intake_ignored"' in line for line in lines) == 1


def test_status_of_unknown_workflow_fails(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["status", "wf-unknown"], env=env(tmp_path))
    assert result.exit_code == 2


def test_decide_and_provide_info(tmp_path: Path) -> None:
    runner = CliRunner()
    e = env(tmp_path)
    invoice = str(INVOICES / "invoice_1027.json")
    assert (
        runner.invoke(app, ["run", "--invoice", invoice, "--intake-id", "c2"], env=e).exit_code == 0
    )
    wid = workflow_id_for("c2")

    refused = runner.invoke(
        app,
        [
            "decide",
            wid,
            "--reviewer",
            "dev.reviewer",
            "--decision",
            "approve",
            "--reason",
            "x" * 12,
        ],
        env=e,
    )
    assert refused.exit_code == 2 and "NOT_ALLOWED" in refused.output

    asked = runner.invoke(
        app,
        [
            "decide",
            wid,
            "--reviewer",
            "dev.reviewer",
            "--decision",
            "request_information",
            "--reason",
            "Which PO should this invoice use?",
        ],
        env=e,
    )
    assert asked.exit_code == 0 and "AWAITING_INFORMATION" in asked.output

    given = runner.invoke(
        app,
        ["provide-info", wid, "--actor", "dev.reviewer", "--note", "PO is still pending."],
        env=e,
    )
    assert given.exit_code == 0 and "review cycle 2" in given.output

    bad = runner.invoke(
        app,
        [
            "decide",
            wid,
            "--reviewer",
            "dev.supervisor",
            "--decision",
            "correct_data",
            "--reason",
            "Wrong PO reference.",
            "--correct",
            "po_id",
        ],
        env=e,
    )
    assert bad.exit_code == 2 and "FIELD=VALUE" in bad.output

    fixed = runner.invoke(
        app,
        [
            "decide",
            wid,
            "--reviewer",
            "dev.supervisor",
            "--decision",
            "correct_data",
            "--reason",
            "Wrong PO reference.",
            "--correct",
            "po_id=PO-501",
        ],
        env=e,
    )
    assert fixed.exit_code == 0, fixed.output
    assert "Workflow status:" in fixed.output


def test_init_db_creates_and_migrates_idempotently(tmp_path: Path) -> None:
    import sqlite3

    runner, e = CliRunner(), env(tmp_path)
    first = runner.invoke(app, ["init-db"], env=e)
    assert first.exit_code == 0, first.output
    assert "schema version 1" in first.output
    assert runner.invoke(app, ["init-db"], env=e).exit_code == 0  # a second run is a no-op
    conn = sqlite3.connect(tmp_path / "worker.sqlite3")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert {"intakes", "workflows", "audit_events", "decisions", "actions"} <= tables
