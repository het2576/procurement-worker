"""T0.2: settings, business rules and dev reviewer registry."""

from __future__ import annotations

import decimal
import re
from decimal import Decimal
from pathlib import Path

import pytest

from procurement_worker.config import load_reviewers, load_rules, load_settings
from procurement_worker.errors import ConfigError
from tests.conftest import REVIEWERS_PATH, RULES_PATH


def _write_rules(tmp_path: Path, transform: object) -> Path:
    text = RULES_PATH.read_text(encoding="utf-8")
    assert callable(transform)
    out = tmp_path / "rules.toml"
    out.write_text(transform(text), encoding="utf-8")
    return out


def test_shipped_files_load(rules, reviewers) -> None:  # type: ignore[no-untyped-def]
    assert rules.currencies["INR"].precision == 2
    assert rules.currencies["INR"].amount_tolerance == Decimal("0.00")
    assert rules.money.rounding_mode == decimal.ROUND_HALF_UP
    sup = reviewers.get_reviewer("dev.supervisor")
    assert sup is not None and sup.role == "ap_supervisor"
    inactive = reviewers.get_reviewer("dev.inactive")
    assert inactive is not None and inactive.active is False
    assert reviewers.is_operator("dev.operator")
    assert not reviewers.is_operator("dev.reviewer")


def test_missing_severity_entry_names_the_code(tmp_path: Path) -> None:
    path = _write_rules(tmp_path, lambda t: t.replace('TAX_MISMATCH = "MEDIUM"\n', ""))
    with pytest.raises(ConfigError) as exc:
        load_rules(path)
    assert "TAX_MISMATCH" in str(exc.value)
    assert str(path) in str(exc.value)
    assert "\n" not in str(exc.value)


def test_float_tolerance_rejected(tmp_path: Path) -> None:
    path = _write_rules(
        tmp_path,
        lambda t: t.replace('amount_tolerance = "0.00"', "amount_tolerance = 0.01", 1),
    )
    with pytest.raises(ConfigError) as exc:
        load_rules(path)
    assert "currencies.INR.amount_tolerance" in str(exc.value)
    assert "float" in str(exc.value)


def test_code_in_blocking_and_incomplete_rejected(tmp_path: Path) -> None:
    path = _write_rules(
        tmp_path,
        lambda t: t.replace(
            'incomplete_codes = ["MISSING_ITEM_ID", "MISSING_FIELD"]',
            'incomplete_codes = ["MISSING_ITEM_ID", "MISSING_FIELD", "SUPPLIER_MISMATCH"]',
        ),
    )
    with pytest.raises(ConfigError, match="SUPPLIER_MISMATCH"):
        load_rules(path)


def test_po_not_found_not_allowed_in_classification(tmp_path: Path) -> None:
    path = _write_rules(
        tmp_path,
        lambda t: t.replace(
            'incomplete_codes = ["MISSING_ITEM_ID", "MISSING_FIELD"]',
            'incomplete_codes = ["MISSING_ITEM_ID", "MISSING_FIELD", "PO_NOT_FOUND"]',
        ),
    )
    with pytest.raises(ConfigError, match="PO_NOT_FOUND"):
        load_rules(path)


def test_bad_rounding_name(tmp_path: Path) -> None:
    path = _write_rules(tmp_path, lambda t: t.replace("ROUND_HALF_UP", "ROUND_SOMETIMES"))
    with pytest.raises(ConfigError, match=r"money\.rounding"):
        load_rules(path)


def test_unknown_permission_decision(tmp_path: Path) -> None:
    path = _write_rules(
        tmp_path, lambda t: t.replace('ap_reviewer = ["APPROVE",', 'ap_reviewer = ["PAY",')
    )
    with pytest.raises(ConfigError, match="permissions"):
        load_rules(path)


def test_invalid_toml_is_one_line(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text("rules_version = \n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_rules(path)
    assert str(path) in str(exc.value)


def _write_reviewers(tmp_path: Path, extra: str) -> Path:
    out = tmp_path / "reviewers.toml"
    out.write_text(REVIEWERS_PATH.read_text(encoding="utf-8") + extra, encoding="utf-8")
    return out


def test_reviewer_role_not_in_permissions(tmp_path: Path, rules) -> None:  # type: ignore[no-untyped-def]
    path = _write_reviewers(
        tmp_path,
        '\n[[reviewers]]\nid = "dev.cfo"\ndisplay_name = "CFO"\nrole = "cfo"\nactive = true\n',
    )
    with pytest.raises(ConfigError, match=r"'cfo'"):
        load_reviewers(path, rules)


def test_duplicate_reviewer_id(tmp_path: Path, rules) -> None:  # type: ignore[no-untyped-def]
    path = _write_reviewers(
        tmp_path,
        '\n[[reviewers]]\nid = "dev.reviewer"\ndisplay_name = "Again"\nrole = "ap_reviewer"\n',
    )
    with pytest.raises(ConfigError, match="duplicate"):
        load_reviewers(path, rules)


def test_system_id_rejected(tmp_path: Path, rules) -> None:  # type: ignore[no-untyped-def]
    path = _write_reviewers(
        tmp_path,
        '\n[[reviewers]]\nid = "system.bot"\ndisplay_name = "Bot"\nrole = "ap_reviewer"\n',
    )
    with pytest.raises(ConfigError, match="system"):
        load_reviewers(path, rules)


def test_settings_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PW_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("PW_LLM_MODEL", "")
    monkeypatch.setenv("PW_LLM_API_KEY", "sk-very-secret-value")
    monkeypatch.setenv("PW_LLM_MAX_RETRIES", "3")
    monkeypatch.setenv("PW_INVESTIGATION_ENABLED", "false")
    s = load_settings(env_file=None)
    assert s.llm_provider == "anthropic"
    assert s.llm_model is None
    assert s.llm_max_retries == 3
    assert s.investigation_enabled is False
    assert s.llm_api_key is not None
    assert s.llm_api_key.get_secret_value() == "sk-very-secret-value"
    assert "sk-very-secret-value" not in repr(s)
    assert "sk-very-secret-value" not in str(s)


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [k for k in __import__("os").environ if k.startswith("PW_")]:
        monkeypatch.delenv(key)
    s = load_settings(env_file=None)
    assert s.llm_provider == "fake"
    assert s.worker_db_path == Path("var/worker.sqlite3")


def test_settings_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PW_LLM_MAX_RETRIES", "99")
    with pytest.raises(ConfigError, match=re.escape("llm_max_retries")):
        load_settings(env_file=None)
