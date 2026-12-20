"""T1.7: the `reconcile` CLI command."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from procurement_worker.main import app
from tests.conftest import INVOICES, POS, ROOT


@pytest.fixture(autouse=True)
def _run_from_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)


def _run(inv: str, p: str, *extra: str):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(
        app,
        [
            "reconcile",
            "--invoice",
            str(INVOICES / f"invoice_{inv}.json"),
            "--po",
            str(POS / f"po_{p}.json"),
            *extra,
        ],
    )


def test_matched_exits_zero() -> None:
    result = _run("1040", "501")
    assert result.exit_code == 0, result.output
    assert "MATCHED" in result.output


def test_discrepancy_exits_one() -> None:
    result = _run("1024", "501")
    assert result.exit_code == 1, result.output
    assert "QUANTITY" in result.output
    assert "difference +10; amount impact 5000.00 INR" in result.output


def test_invalid_exits_two() -> None:
    result = _run("1030", "501")
    assert result.exit_code == 2, result.output
    assert "/line_items/0/quantity" in result.output


def test_json_output() -> None:
    result = _run("1024", "501", "--json")
    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["status"] == "DISCREPANCY"
    assert data["discrepancies"][0]["amount_impact"] == "5000.00"
