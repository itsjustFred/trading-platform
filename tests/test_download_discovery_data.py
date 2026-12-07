"""Tests for scripts/download_discovery_data.py — the cached-data gate."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from scripts.download_discovery_data import existing_is_sufficient
from shared import ohlcv_store


def _write_bars(data_dir: Path, symbol: str, periods: int) -> Path:
    stamps = pd.date_range("2024-01-01", periods=periods, freq="D", tz="UTC")
    return ohlcv_store.write_frame(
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


def test_existing_is_sufficient_reads_the_row_count(tmp_path):
    entry, _frame = ohlcv_store.load_dataset(tmp_path, "AAPL", "1d")
    assert entry is None
    assert existing_is_sufficient(entry, "1d") is False

    # Just under the 1d minimum: still insufficient.
    _write_bars(tmp_path, "AAPL", 249)
    entry, _frame = ohlcv_store.load_dataset(tmp_path, "AAPL", "1d")
    assert entry is not None
    assert existing_is_sufficient(entry, "1d") is False

    # At the minimum (250): sufficient.
    _write_bars(tmp_path, "AAPL", 250)
    entry, _frame = ohlcv_store.load_dataset(tmp_path, "AAPL", "1d")
    assert existing_is_sufficient(entry, "1d") is True


def test_existing_is_sufficient_refuses_a_missing_dataset():
    """A miss is a miss: the gate returns False instead of crashing on the
    ``None`` entry."""
    assert existing_is_sufficient(None, "1d") is False
