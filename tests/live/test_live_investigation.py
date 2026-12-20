"""T4.4: optional smoke test against the configured real LLM provider.

Skipped unless PW_RUN_LIVE_TESTS=1 and a real provider is configured in the environment or .env.
Run with:  PW_RUN_LIVE_TESTS=1 uv run pytest -m live -q
Only synthetic fixture data is sent (PRD §14).
"""

from __future__ import annotations

import pytest

from procurement_worker.config import load_rules, load_settings
from procurement_worker.investigation import Investigator
from procurement_worker.llm import make_llm_client
from procurement_worker.models import InvestigationStatus
from procurement_worker.reconciliation import reconcile
from tests.conftest import RULES_PATH
from tests.support import fixed_clock
from tests.unit.helpers import invoice, po

pytestmark = pytest.mark.live


def test_live_investigation_on_invoice_1024() -> None:
    settings = load_settings()
    if not settings.run_live_tests:
        pytest.skip("set PW_RUN_LIVE_TESTS=1 to run live tests")
    if settings.llm_provider == "fake" or not settings.llm_model:
        pytest.skip("configure PW_LLM_PROVIDER (not fake) and PW_LLM_MODEL")
    rules = load_rules(RULES_PATH)
    settings = settings.model_copy(update={"investigation_enabled": True})
    investigator = Investigator(make_llm_client(settings), settings, rules, fixed_clock)
    inv, p = invoice(1024, rules), po(501, rules)
    outcome = investigator.investigate(reconcile(inv, p, rules), inv, p)

    assert outcome.status in (InvestigationStatus.COMPLETED, InvestigationStatus.INVALID_OUTPUT), (
        outcome.error
    )
    assert outcome.latency_ms is not None and outcome.attempts >= 1
    secret = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
    if secret:
        assert secret not in outcome.model_dump_json()
