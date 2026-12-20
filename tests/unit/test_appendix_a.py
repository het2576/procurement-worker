"""T1.7: golden test for PRD Appendix A, and the reconciliation dependency boundary."""

from __future__ import annotations

import ast
import inspect
from decimal import Decimal

from procurement_worker import models, money, reconciliation, validation
from procurement_worker.config import RulesConfig
from procurement_worker.models import ReconciliationStatus
from procurement_worker.reconciliation import reconcile
from tests.unit.helpers import invoice, po

FORBIDDEN = ("langgraph", "langchain", "anthropic", "openai", "httpx", "sqlite3")
FORBIDDEN_LOCAL = ("llm", "db", "execution", "graph", "nodes", "service", "investigation")


def test_appendix_a_golden(rules: RulesConfig) -> None:
    res = reconcile(invoice("1024", rules), po("501", rules), rules)
    assert res.status is ReconciliationStatus.DISCREPANCY
    assert res.requires_human_review is True
    assert len(res.discrepancies) == 1
    d = res.discrepancies[0]
    assert d.difference == Decimal("10")
    assert d.amount_impact == Decimal("5000.00")


def _imports(module: object) -> set[str]:
    tree = ast.parse(inspect.getsource(module))  # type: ignore[arg-type]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_pure_modules_import_no_orchestration_or_llm_code() -> None:
    for module in (reconciliation, models, money, validation):
        for name in _imports(module):
            root = name.split(".")[0]
            assert root not in FORBIDDEN, f"{module.__name__} imports {name}"
            if name.startswith("procurement_worker."):
                local = name.split(".")[1]
                assert local not in FORBIDDEN_LOCAL, f"{module.__name__} imports {name}"
