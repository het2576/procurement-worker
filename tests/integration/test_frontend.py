"""The web dashboard's own tests (frontend/tests, Node's built-in runner, no packages).

They check the dashboard's pure modules and its source rules: no HTML parsing of data, no
floats for money, nothing loaded from other origins. They need Node 22+; without Node they are
skipped here and can be run with `cd frontend && npm test`.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from tests.conftest import ROOT

FRONTEND = ROOT / "frontend"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_frontend_unit_tests_pass() -> None:
    tests = sorted(str(p) for p in (FRONTEND / "tests").glob("*.test.js"))
    assert tests, "no frontend tests found"
    result = subprocess.run(
        ["node", "--test", *tests],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
    assert "# fail 0" in result.stdout


def test_frontend_has_no_package_dependencies() -> None:
    import json

    manifest = json.loads((FRONTEND / "package.json").read_text(encoding="utf-8"))
    assert manifest.get("type") == "module"
    for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        assert not manifest.get(key), f"frontend/package.json must not declare {key}"
