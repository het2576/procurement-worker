"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from procurement_worker.config import ReviewerRegistry, RulesConfig, load_reviewers, load_rules

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
INVOICES = DATA / "invoices"
POS = DATA / "purchase_orders"
RULES_PATH = ROOT / "config" / "rules.toml"
REVIEWERS_PATH = ROOT / "config" / "reviewers.dev.toml"


@pytest.fixture(scope="session")
def rules() -> RulesConfig:
    return load_rules(RULES_PATH)


@pytest.fixture(scope="session")
def reviewers(rules: RulesConfig) -> ReviewerRegistry:
    return load_reviewers(REVIEWERS_PATH, rules)


@pytest.fixture(autouse=True)
def _no_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLAUDE.md rule 12: tests never reach the network. Only `live` tests may connect."""
    if request.node.get_closest_marker("live"):
        return
    import socket

    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: object) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise RuntimeError(f"network access attempted in a test: {address!r}")
        real_connect(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(
        socket.socket,
        "connect_ex",
        lambda self, address: (_ for _ in ()).throw(
            RuntimeError(f"network access attempted in a test: {address!r}")
        ),
    )
