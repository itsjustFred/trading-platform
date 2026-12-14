from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from runner.engines.base import BacktestConfig
from runner.engines.native_adapter import NativeAdapter
from tests.builders import make_backtest_config

STRATEGY = """
import pandas as pd

STRATEGY_META = {"name": "sma_demo", "parameters": {"window": 3}}


def generate_signals(df: pd.DataFrame, params: dict):
    close = df["close"]
    sma = close.rolling(int(params.get("window", 3))).mean()
    entries = close > sma
    exits = close < sma
    return entries, exits, {"sma": sma}
"""


def _config(tmp_path: Path, symbols: list[str]) -> BacktestConfig:
    return make_backtest_config(risk_per_trade_pct=0.01, parameters={"fees": "zero"},
        strategy_name="sma_demo",
        symbols=symbols,
        timeframe="1d",
        start_date="2024-01-01",
        end_date="2024-02-01",
        initial_capital=100_000.0,
        data_dir=str(tmp_path / "data"),
        # These tests only pin the missing-data failure; the fill
        # convention is irrelevant, so declare the legacy close fill.
        signal_exit_fill="close",
    )


def _write_strategy(tmp_path: Path) -> Path:
    strategy = tmp_path / "sma_demo.py"
    strategy.write_text(STRATEGY, encoding="utf-8")
    return strategy


def _write_ohlcv(tmp_path: Path, symbol: str) -> None:
    from shared import ohlcv_store

    stamps = pd.date_range("2024-01-02", periods=20, freq="D", tz="UTC")
    close = [100.0 + i for i in range(len(stamps))]
    ohlcv_store.write_frame(
        tmp_path / "data",
        "test",
        symbol,
        "1d",
        pd.DataFrame(
            {
                "timestamp": stamps,
                "open": close,
                "high": [c + 1 for c in close],
                "low": [c - 1 for c in close],
                "close": close,
                "volume": [1000.0] * len(stamps),
            }
        ),
        asset_class="equities",
    )


def test_missing_symbol_data_fails_loudly(tmp_path):
    strategy = _write_strategy(tmp_path)
    _write_ohlcv(tmp_path, "SPY")  # QQQ deliberately missing

    adapter = NativeAdapter()
    config = _config(tmp_path, ["QQQ"])
    with pytest.raises(RuntimeError, match="QQQ"):
        adapter.run(config, str(strategy))
