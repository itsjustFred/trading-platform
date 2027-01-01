"""``keep_indicators`` must reach the native adapter, or the saved backtest has none.

The per-symbol engines build the series, but the adapter assembled its result
without them, so ``--keep-indicators`` saved nothing.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from runner.engines import native_adapter
from tests.builders import make_backtest_config

STRATEGY = """
import pandas as pd


def generate_signals(df, params):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[1] = True
    exits.iloc[5] = True
    return entries, exits, {"mid": (df["high"] + df["low"]) / 2}, []
"""


def _frame() -> pd.DataFrame:
    close = [100.5 + i for i in range(10)]
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=10, freq="1D", tz="UTC"),
            "open": [value - 0.5 for value in close],
            "high": [value + 0.5 for value in close],
            "low": [value - 1.5 for value in close],
            "close": close,
            "volume": [1000] * 10,
        }
    )


def _run(tmp_path: Path, monkeypatch, *, symbols: list[str], **overrides):
    strategy = tmp_path / "mid_line.py"
    strategy.write_text(STRATEGY, encoding="utf-8")
    monkeypatch.setattr(native_adapter, "load_ohlcv", lambda *_a, **_k: _frame())
    config = make_backtest_config(
        strategy_name="mid-line",
        symbols=symbols,
        timeframe="1d",
        start_date="2024-01-01",
        end_date="2024-01-11",
        initial_capital=100_000,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        **overrides,
    )
    return native_adapter.NativeAdapter().run(config, str(strategy))


def test_indicators_are_dropped_by_default(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, symbols=["TEST"]).indicators == []


@pytest.mark.parametrize("symbols", [["TEST"], ["TEST", "OTHER"]])
def test_kept_indicators_name_the_symbol_they_belong_to(tmp_path, monkeypatch, symbols):
    result = _run(tmp_path, monkeypatch, symbols=symbols, keep_indicators=True)

    assert [(series.name, series.style["symbol"]) for series in result.indicators] == [
        ("mid", symbol) for symbol in symbols
    ]
    frame = _frame()
    expected = ((frame["high"] + frame["low"]) / 2).tolist()
    for series in result.indicators:
        assert [point["value"] for point in series.data] == expected
