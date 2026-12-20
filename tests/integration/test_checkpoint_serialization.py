"""T3.2: typed state round-trips through the allowlisted SQLite checkpointer."""

from __future__ import annotations

import logging
import warnings
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from procurement_worker.graph import build_graph, make_checkpointer
from procurement_worker.models import (
    Invoice,
    ReconciliationResult,
    ReconciliationStatus,
    WorkflowStatus,
)
from tests.support import initial_state, make_ctx


def test_state_round_trips_without_unregistered_types(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "checkpoints.sqlite3"
    config: Any = {"configurable": {"thread_id": "t1"}}
    ctx = make_ctx(tmp_path)
    caplog.set_level(logging.DEBUG)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build_graph(checkpointer=make_checkpointer(path)).invoke(
            initial_state("1024"), config, context=ctx
        )
        # Simulated restart: a NEW checkpointer and graph on the same file.
        values = build_graph(checkpointer=make_checkpointer(path)).get_state(config).values

    assert isinstance(values["invoice"], Invoice)
    assert isinstance(values["invoice"].line_items[0].quantity, Decimal)
    assert isinstance(values["reconciliation_result"], ReconciliationResult)
    assert values["reconciliation_result"].status is ReconciliationStatus.DISCREPANCY
    assert values["workflow_status"] is WorkflowStatus.AWAITING_REVIEW
    assert values["reconciliation_result"].discrepancies[0].amount_impact == Decimal("5000.00")

    messages = [r.getMessage() for r in caplog.records] + [str(w.message) for w in caught]
    offending = [m for m in messages if "unregistered type" in m.lower()]
    assert not offending, offending
