"""#748: strategies learn the trading start; warm-up entries never trade."""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd
import pytest

from runner.engine_pkg.trading_engine import TradeEngine
from runner.engines.base import BacktestConfig
from runner.engines.native_adapter import NativeAdapter
from shared import ohlcv_store
from shared.trading_start import trading_start
from tests.builders import make_backtest_config

PARAMETERS = {"fees": "zero", "slippage": "none"}
# Bars 0..2 are warm-up, bar 3 is the first bar of the trading window.
FIRST_WINDOW_BAR = 3
START = "2024-01-01 03:00"


def _frame(periods: int = 8) -> pd.DataFrame:
    base = [100.0 + i for i in range(periods)]
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=periods, freq="h", tz="UTC"),
            "open": base,
            "high": [v + 0.5 for v in base],
            "low": [v - 0.5 for v in base],
            "close": [v + 0.2 for v in base],
            "volume": [1000.0] * periods,
        }
    )


def _config(*, warmup: bool = True, start: str = START) -> BacktestConfig:
    return BacktestConfig(
        risk_per_trade_pct=0.01,
        strategy_name="test",
        symbols=["T"],
        timeframe="1h",
        start_date=start,
        end_date="2024-01-02",
        initial_capital=100_000.0,
        warmup_start="2024-01-01 00:00" if warmup else "",
        parameters=dict(PARAMETERS),
    )


def _signals(df, entry_bars, exit_bars=(), **columns):
    entries = pd.Series([i in entry_bars for i in range(len(df))], index=df.index)
    exits = pd.Series([i in exit_bars for i in range(len(df))], index=df.index)
    indicators = {name: pd.Series(value, index=df.index) for name, value in columns.items()}
    return entries, exits, indicators, []


def _one_position_strategy(df, params):
    """Wants to enter on every bar but holds one simulated position for 4 bars."""
    start = trading_start(df)
    entry_bars: set[int] = set()
    exit_bars: set[int] = set()
    exit_due = -1
    for i, moment in enumerate(df["timestamp"]):
        if i == exit_due:
            exit_bars.add(i)
        if i <= exit_due:
            continue
        if start is not None and moment < start:
            continue
        entry_bars.add(i)
        exit_due = i + 4
    return _signals(df, entry_bars, exit_bars)


def test_stateful_strategy_takes_first_window_entry():
    result = TradeEngine(_config(), symbol="T").run(_frame(), _one_position_strategy)

    # Signal on the first window bar, market fill at the next bar's open.
    assert result.trades[0].entry_time.startswith("2024-01-01T04:00")


@pytest.mark.parametrize("kwargs_style", [False, True])
def test_strategy_receives_utc_start_without_touching_parameters(kwargs_style):
    seen: list[tuple[pd.Timestamp | None, dict]] = []

    def by_params(df, params):
        seen.append((trading_start(df.copy()), dict(params)))
        return _signals(df, ())

    def by_kwargs(df, length=3):
        seen.append((trading_start(df.copy()), {}))
        return _signals(df, ())

    config = _config()
    TradeEngine(config, symbol="T").run(_frame(), by_kwargs if kwargs_style else by_params)

    start, params = seen[0]
    assert start == pd.Timestamp(START, tz="UTC")
    assert str(start.tz) == "UTC"
    assert config.parameters == PARAMETERS
    assert "trading_start" not in params


def test_no_start_without_warmup_even_if_the_frame_carries_one():
    seen: list[pd.Timestamp | None] = []

    def strategy(df, params):
        seen.append(trading_start(df))
        return _signals(df, ())

    frame = _frame()
    frame.attrs["trading_start"] = "2030-01-01T00:00:00+00:00"
    TradeEngine(_config(warmup=False), symbol="T").run(frame, strategy)

    assert seen == [None]


@pytest.mark.parametrize(
    "order",
    [
        {},
        {"entry_order_type": "limit", "entry_price": 200.0},
        {"entry_order_type": "stop", "entry_price": 50.0},
    ],
    ids=["market", "limit", "stop"],
)
def test_warmup_entries_never_trade_and_are_counted_once(order, caplog):
    def run(entry_bars):
        def strategy(df, params):
            return _signals(df, entry_bars, (6,), **order)

        return TradeEngine(_config(), symbol="T").run(_frame(), strategy)

    clean = run((FIRST_WINDOW_BAR,))
    with caplog.at_level(logging.WARNING):
        # Bar 2 is the last warm-up bar: its next-open fill would be in-window.
        dirty = run((0, FIRST_WINDOW_BAR - 1, FIRST_WINDOW_BAR))

    assert len(clean.trades) == 1
    assert [t.entry_time for t in dirty.trades] == [t.entry_time for t in clean.trades]
    assert dirty.equity_curve == clean.equity_curve
    assert dirty.stats["warmup_entries_dropped"] == 2
    assert "warmup_entries_dropped" not in clean.stats
    messages = [r.getMessage() for r in caplog.records if "warm-up" in r.getMessage()]
    assert len(messages) == 1
    assert "2" in messages[0]


_ADAPTER_STRATEGY = """
import pandas as pd

STRATEGY_META = {"name": "warmup_signals", "version": "1.0"}

def generate_signals(df, params):
    entries = pd.Series([i in (0, 2, 4) for i in range(len(df))], index=df.index)
    exits = pd.Series([i == 6 for i in range(len(df))], index=df.index)
    return entries, exits, {}, []
"""


def test_adapter_sums_dropped_warmup_entries_across_symbols(tmp_path: Path):
    strategy_path = tmp_path / "warmup_signals.py"
    strategy_path.write_text(_ADAPTER_STRATEGY)
    for symbol in ("AAA", "BBB"):
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", _frame(), asset_class="equities"
        )
    config = make_backtest_config(
        risk_per_trade_pct=0.01,
        strategy_name="warmup_signals",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date=START,
        end_date="2024-01-02",
        warmup_start="2024-01-01",
        initial_capital=100_000,
        modeling_resolution="main_timeframe",
        data_dir=str(tmp_path),
        parameters=dict(PARAMETERS),
    )

    result = NativeAdapter().run(config, str(strategy_path))

    assert result.stats["warmup_entries_dropped"] == 4
