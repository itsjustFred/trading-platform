from __future__ import annotations

import importlib.util
from pathlib import Path

import pandas as pd

from shared.strategy_registry import DEFAULT_STRATEGIES_DIR, iter_strategy_files

REPO_ROOT = Path(__file__).resolve().parent.parent
STRATEGIES_DIR = DEFAULT_STRATEGIES_DIR

def _write_ohlcv(data_root: Path, symbol: str, timeframe: str, frame: pd.DataFrame) -> None:
    from shared import ohlcv_store

    ohlcv_store.write_frame(
        data_root, "test_source", symbol, timeframe, frame, asset_class="equities"
    )

def _load_module(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def _make_price_df(periods: int = 500, freq: str = "D") -> pd.DataFrame:
    timestamp = pd.date_range("2023-01-01", periods=periods, freq=freq, tz="UTC")
    close = pd.Series(range(periods), dtype=float) * 0.5 + 100.0
    return pd.DataFrame(
        {
            "timestamp": timestamp,
            "open": close + 0.1,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1000,
        }
    )

def test_all_strategies_return_entries_exits_and_indicators_dict():
    df = _make_price_df()

    for strategy_path in iter_strategy_files(STRATEGIES_DIR):
        if strategy_path.name == "tiingo_sentiment.py":
            # Blocked skeleton: generate_signals raises NotImplementedError by
            # design (no news feed); covered by its own blocked-behavior test.
            continue

        module = _load_module(strategy_path)
        output = module.generate_signals(df.copy(), {})
        assert isinstance(output, tuple), strategy_path.name
        assert len(output) in {3, 4}, strategy_path.name
        entries, exits, indicators = output[:3]
        assert len(pd.Series(entries)) == len(df), strategy_path.name
        assert len(pd.Series(exits)) == len(df), strategy_path.name
        assert isinstance(indicators, dict), strategy_path.name
        assert indicators, strategy_path.name
        if len(output) == 4:
            assert isinstance(output[3], list), strategy_path.name
