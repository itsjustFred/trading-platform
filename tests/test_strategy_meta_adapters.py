from __future__ import annotations

import importlib.util
from pathlib import Path

import pandas as pd

from runner.engines._shared import resolve_max_leverage
from runner.engines.pynecore_adapter import (
    _build_drawings,
    _enrich_trades_with_context,
    _load_strategy_artifacts,
    _normalize_trade_context,
)
from shared.models import Trade, TradeExit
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
        if strategy_path.name.startswith("pynecore_"):
            continue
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

def test_default_max_leverage_is_unlevered():
    assert resolve_max_leverage(None) == 2.0
    assert resolve_max_leverage(1.0) == 1.0

def test_pynecore_trade_context_enrichment_promotes_directional_prices():
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC"),
            "open": [100, 101, 102, 103],
            "high": [101, 102, 103, 104],
            "low": [99, 100, 101, 102],
            "close": [100, 101, 102, 103],
            "volume": [1, 1, 1, 1],
        }
    )
    trade = Trade(
        id=1,
        symbol="AAPL",
        direction="SHORT",
        entry_time="2024-01-02T00:00:00+00:00",
        entry_price=101.0,
        quantity=1.0,
        exits=[TradeExit(time="2024-01-03T00:00:00+00:00", price=102.0, quantity=1.0, pnl=-1.0)],
        pnl=-1.0,
    )
    context = _normalize_trade_context(
        {
            "Fast_SMA": pd.Series([99.0, 100.0, 101.0, 102.0], index=df.index),
            "sl_price_long": pd.Series([98.0, 99.0, 100.0, 101.0], index=df.index),
            "sl_price_short": pd.Series([102.0, 103.0, 104.0, 105.0], index=df.index),
            "tp_price_long": pd.Series([104.0, 105.0, 106.0, 107.0], index=df.index),
            "tp_price_short": pd.Series([96.0, 95.0, 94.0, 93.0], index=df.index),
        },
        df.index,
    )

    _enrich_trades_with_context([trade], context, df)

    assert trade.meta["Fast_SMA"] == 100.0
    assert trade.meta["sl_price"] == 103.0
    assert trade.meta["tp_price"] == 95.0
    assert "sl_price_long" not in trade.meta
    assert "sl_price_short" not in trade.meta

def test_pynecore_helper_namespace_supports_build_drawings(tmp_path: Path):
    strategy_path = tmp_path / "pyne_drawings.py"
    strategy_path.write_text(
        """
STRATEGY_META = {"name": "Pyne Drawings"}
"""
    )
    helper_path = tmp_path / "pyne_drawings_context.py"
    helper_path.write_text(
        """
def build_trade_context(df, params):
    return {"Fast": df["close"]}

def build_drawings(df, params, trades, symbol):
    return [
        {
            "type": "marker",
            "time": df.loc[0, "timestamp"],
            "position": "aboveBar",
            "shape": "circle",
            "color": "#f59e0b",
            "text": f"{symbol}:{len(trades)}",
        }
    ]
"""
    )

    strategy_name, context_builder, drawings_builder = _load_strategy_artifacts(
        str(strategy_path),
        "fallback",
    )
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC"),
            "close": [100.0, 101.0],
        }
    )
    trade = Trade(
        id=1,
        symbol="SPY",
        direction="LONG",
        entry_time="2024-01-01T00:00:00+00:00",
        entry_price=100.0,
        quantity=1.0,
        exits=[TradeExit(time="2024-01-02T00:00:00+00:00", price=101.0, quantity=1.0, pnl=1.0)],
        pnl=1.0,
    )

    drawings = _build_drawings(drawings_builder, df, {}, [trade], "SPY")

    assert strategy_name == "Pyne Drawings"
    assert context_builder is not None
    assert len(drawings) == 1
    assert drawings[0]["text"] == "SPY:1"
    assert drawings[0]["symbol"] == "SPY"


def test_strategy_meta_extraction_decodes_as_compiler_sees_it(tmp_path: Path):
    """Survivor #10: metadata is extracted from the source exactly as the
    compiler decodes it, honouring the PEP 263 coding cookie. A latin-1
    cookie makes the non-ASCII metadata a single byte per character, which is
    invalid UTF-8: a naive ``source_bytes.decode('utf-8')`` would see
    different text than ``compile`` (or fail), so extraction must use
    ``decode_strategy_source``.
    """
    source = (
        "# -*- coding: latin-1 -*-\n"
        "STRATEGY_META = {'name': 'Cr\u00e8me br\u00fbl\u00e9e'}\n"
    ).encode("latin-1")
    strategy = tmp_path / "demo.py"
    strategy.write_bytes(source)

    strategy_name, _, _ = _load_strategy_artifacts(str(strategy), "fallback")

    assert strategy_name == "Cr\u00e8me br\u00fbl\u00e9e"
