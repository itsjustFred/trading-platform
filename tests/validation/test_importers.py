"""Base importer acceptance tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from validation.importers import BaseImporter, MT5HTMLImporter
from validation.reference import ValidationReference

FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "validation"


def test_importer_package_exports_supported_importers() -> None:
    import validation.importers as pkg

    assert issubclass(MT5HTMLImporter, BaseImporter)
    # ``from validation.importers import *`` must expose the importer;
    # a name dropped from ``__all__`` would silently break star imports.
    assert "MT5HTMLImporter" in pkg.__all__
    assert pkg.MT5HTMLImporter is MT5HTMLImporter


def test_base_importer_cannot_be_instantiated() -> None:
    with pytest.raises(TypeError):
        BaseImporter()


def test_html_importer_normalizes_to_validation_reference_from_any_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    ref = MT5HTMLImporter().load(FIXTURE_ROOT / "mt5_html" / "hedged_partial_open.htm")

    assert isinstance(ref, ValidationReference)
    assert ref.source_framework == "mt5_html"
    assert ref.strategy_name == "Synthetic Hedge Partial Fixture"
    assert ref.symbol == "EURUSD"
    assert ref.timeframe == "h1"
    assert len(ref.trades) == 3
    assert ref.stats["total_trades"] == 3


def test_importer_missing_source_raises_file_not_found() -> None:
    with pytest.raises(FileNotFoundError):
        MT5HTMLImporter().load(FIXTURE_ROOT / "mt5_html" / "missing.htm")
