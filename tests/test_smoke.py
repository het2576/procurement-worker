"""Smoke tests: every module imports, and the CLI runs."""

from __future__ import annotations

import importlib
import pkgutil

from typer.testing import CliRunner

import procurement_worker
from procurement_worker.main import app


def test_every_module_imports() -> None:
    names = [
        m.name
        for m in pkgutil.walk_packages(procurement_worker.__path__, prefix="procurement_worker.")
    ]
    assert names, "no modules found"
    for name in names:
        importlib.import_module(name)


def test_version_command() -> None:
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "0.1.0"
