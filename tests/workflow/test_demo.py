"""T6.3: the eight PRD §19 demo scenarios each end with RESULT: PASS."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from procurement_worker.main import DEMO_SCENARIOS, app, run_demo_scenario
from tests.conftest import ROOT

pytestmark = pytest.mark.slow


@pytest.fixture
def in_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)  # scenarios read data/ and config/ relative to the project root


@pytest.mark.usefixtures("in_root")
def test_all_eight_scenarios_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert sorted(DEMO_SCENARIOS) == list(range(1, 9))
    for number in DEMO_SCENARIOS:
        ok = run_demo_scenario(number, root=tmp_path)
        out = capsys.readouterr().out
        assert ok, out
        assert out.startswith(f"== Scenario {number} — ")
        assert "RESULT: PASS" in out and "[MISSING]" not in out
        assert (tmp_path / str(number) / "worker.sqlite3").is_file()


@pytest.mark.usefixtures("in_root")
def test_scenario_transcripts_show_the_key_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_demo_scenario(2, root=tmp_path)
    two = capsys.readouterr().out
    assert "difference +10; amount impact 5000.00 INR" in two
    assert "AI-generated suggestion — not verified" in two
    run_demo_scenario(3, root=tmp_path)
    assert "refused (NOT_ALLOWED)" in capsys.readouterr().out
    run_demo_scenario(8, root=tmp_path)
    assert "second execution: DUPLICATE_PREVENTED" in capsys.readouterr().out


def test_scenario_number_is_validated() -> None:
    assert CliRunner().invoke(app, ["demo", "9"]).exit_code == 2
