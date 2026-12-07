"""Tests for scripts/run_discovery_grid_backtests.py — the cell data gate."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from scripts import run_discovery_grid_backtests as script


def _write_bars(data_dir: Path, symbol: str, periods: int) -> None:
    from shared import ohlcv_store

    stamps = pd.date_range("2024-01-01", periods=periods, freq="D", tz="UTC")
    ohlcv_store.write_frame(
        data_dir,
        "yfinance",
        symbol,
        "1d",
        pd.DataFrame(
            {
                "timestamp": stamps,
                "open": [100.0] * periods,
                "high": [101.0] * periods,
                "low": [99.0] * periods,
                "close": [100.5] * periods,
                "volume": [1000.0] * periods,
            }
        ),
        asset_class="equities",
    )


def test_date_bounds_reads_the_stored_window(tmp_path, monkeypatch):
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    _write_bars(tmp_path, "AAPL", 5)

    assert script.date_bounds("AAPL", "1d") == ("2024-01-01", "2024-01-05")


def test_date_bounds_refuses_a_missing_dataset(tmp_path, monkeypatch):
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)

    import pytest

    with pytest.raises(FileNotFoundError, match="No yfinance dataset"):
        script.date_bounds("AAPL", "1d")


def test_wait_for_data_refuses_an_invalid_timeframe_for_that_cell(tmp_path, monkeypatch):
    """A malformed trials entry is refused for its cell — never raised into
    the polling loop, which would abort the whole grid run."""
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)

    have_data, reason = script.wait_for_data("AAPL", "not_a_timeframe", timeout_seconds=1)

    assert have_data is False
    assert "invalid AAPL/not_a_timeframe" in reason
