"""T1.5: JSON-file PO repository with explicit not-found and versions."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from procurement_worker.errors import DuplicatePORecordError, TransientRepositoryError
from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
from tests.conftest import POS


@pytest.fixture
def po_dir(tmp_path: Path) -> Path:
    target = tmp_path / "purchase_orders"
    shutil.copytree(POS, target)
    return target


def _write_version(path: Path, version: int, **changes: object) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = version
    data.update(changes)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_get_normalises_and_reports_source(po_dir: Path) -> None:
    repo = JsonFilePORepository(po_dir)
    found = repo.get("po-501 ")
    assert found.found is True
    assert found.po_id == "PO-501"
    assert found.version == 1
    assert found.source is not None and found.source.endswith("po_501.json")
    assert found.raw is not None and found.raw["supplier_id"] == "SUP-001"


def test_not_found_is_explicit(po_dir: Path) -> None:
    lookup = JsonFilePORepository(po_dir).get("PO-999")
    assert lookup.found is False
    assert lookup.raw is None and lookup.source is None and lookup.version is None


def test_higher_version_wins(po_dir: Path) -> None:
    v2 = po_dir / "po_501_v2.json"
    shutil.copy(po_dir / "po_501.json", v2)
    _write_version(v2, 2)
    lookup = JsonFilePORepository(po_dir).get("PO-501")
    assert lookup.version == 2
    assert lookup.source is not None and lookup.source.endswith("po_501_v2.json")


def test_equal_versions_rejected(po_dir: Path) -> None:
    shutil.copy(po_dir / "po_501.json", po_dir / "po_501_copy.json")
    with pytest.raises(DuplicatePORecordError, match="PO-501"):
        JsonFilePORepository(po_dir)


def test_reload_picks_up_edit(po_dir: Path) -> None:
    repo = JsonFilePORepository(po_dir)
    _write_version(po_dir / "po_501.json", 2)
    assert repo.get("PO-501").version == 1
    repo.reload()
    assert repo.get("PO-501").version == 2


def test_file_without_po_id_is_skipped(po_dir: Path) -> None:
    (po_dir / "broken.json").write_text(json.dumps({"supplier_id": "SUP-001"}), encoding="utf-8")
    repo = JsonFilePORepository(po_dir)
    assert any("broken.json" in w for w in repo.load_warnings)
    assert not repo.get("SUP-001").found


def test_never_infers_from_supplier(po_dir: Path) -> None:
    repo = JsonFilePORepository(po_dir)
    assert not repo.get("SUP-001").found
    assert not repo.get("").found


def test_returned_raw_is_a_copy(po_dir: Path) -> None:
    repo = JsonFilePORepository(po_dir)
    first = repo.get("PO-501")
    assert first.raw is not None
    first.raw["line_items"][0]["quantity_ordered"] = "999"
    second = repo.get("PO-501")
    assert second.raw is not None
    assert second.raw["line_items"][0]["quantity_ordered"] == "90"


def test_flaky_repository(po_dir: Path) -> None:
    flaky = FlakyPORepository(JsonFilePORepository(po_dir), failures=2)
    for _ in range(2):
        with pytest.raises(TransientRepositoryError):
            flaky.get("PO-501")
    assert flaky.get("PO-501").found
    assert flaky.calls == 3
