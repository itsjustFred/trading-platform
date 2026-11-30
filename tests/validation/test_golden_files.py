"""Regression tests for golden fixture files generated from MT5 HTML reports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from validation.reference import ValidationReference

GOLDEN_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "validation" / "goldens"


def _list_golden_files() -> list[Path]:
    if not GOLDEN_DIR.exists():
        return []
    return sorted(GOLDEN_DIR.glob("*.json"))


class TestGoldenFilesExist:
    def test_at_least_three_golden_files(self):
        files = _list_golden_files()
        assert len(files) >= 3, f"Expected >= 3 golden files, found {len(files)} in {GOLDEN_DIR}"


class TestGoldenFilesLoad:
    def test_each_file_loads_as_validation_reference(self):
        files = _list_golden_files()
        assert files, "No golden files found"
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            ref = ValidationReference.model_validate(data)
            assert isinstance(ref, ValidationReference)
            assert ref.source_framework == "mt5_html"


class TestGoldenTradeCounts:
    def test_each_file_contains_trades(self):
        files = _list_golden_files()
        assert files, "No golden files found"
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            ref = ValidationReference.model_validate(data)
            assert len(ref.trades) > 0, f"{path.name} contains no trades"


class TestGoldenSourcePathPortability:
    """``run_regression`` resolves a relative ``source_path`` against the
    golden file's directory; an absolute path would pin the golden to one
    machine (mutation-testing survivor)."""

    def test_source_path_is_relative_and_resolves(self):
        files = _list_golden_files()
        assert files, "No golden files found"
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            source_path = Path(data["source_path"])
            assert not source_path.is_absolute(), (
                f"{path.name} has absolute source_path {source_path}"
            )
            assert (path.parent / source_path).exists(), (
                f"{path.name} source_path {source_path} does not resolve"
            )


class TestGoldenStats:
    def test_each_file_contains_known_statistics(self):
        files = _list_golden_files()
        assert files, "No golden files found"
        required_stat_keys = {"total_pnl", "gross_profit"}
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            ref = ValidationReference.model_validate(data)
            missing = required_stat_keys - set(ref.stats.keys())
            assert not missing, f"{path.name} missing stats: {missing}"


def test_generator_writes_portable_relative_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-running the generator must keep source_path relative to the
    golden dir — an absolute path would pin one machine's checkout
    (mutation survivor)."""
    import scripts.generate_golden_files as gen

    report = next(
        p for p, _ in gen.REPORTS if p.name == "EURUSD_H1.htm"
    )
    monkeypatch.setattr(gen, "FIXTURE_DIR", tmp_path)
    monkeypatch.setattr(gen, "REPORTS", [(report, "eurusd_h1_golden.json")])

    gen.generate()

    data = json.loads((tmp_path / "eurusd_h1_golden.json").read_text())
    source_path = data["source_path"]
    assert not Path(source_path).is_absolute()
    assert (tmp_path / source_path).resolve() == report.resolve()
