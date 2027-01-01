"""Differential tests for the fast per-bar row path in ``TradeEngine.run``.

``runner/engine_pkg/_bar_row.py`` replaces the per-bar ``frame.iloc[i]``
pandas Series with a lightweight row backed by per-column ExtensionArray
views, and ``combine_first`` with a proven-equivalent dict row. These tests
pin the contract: the lazy (fast-row) path and the eager reference path —
``engine._eager_signal_rows = True``, which keeps the whole loop on real
pandas — must produce identical trades, equity curve, stats, drawings,
meta and warnings on every scenario the engine can produce.

Also pinned here: ``BarRow``/``MergedRow`` unit behaviour against real
pandas Series, and identical refusal text for corrupt bar cells.
"""

from __future__ import annotations

import logging
import math
import warnings
from dataclasses import fields, is_dataclass
from typing import Any

import numpy as np
import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engine_pkg._bar_row import (
    BarRow,
    BarRowSource,
    MergedRow,
    UnsupportedFrameError,
)
from runner.engine_pkg._time import iso_utc_column, to_iso_utc
from runner.engine_pkg.orders import Order, OrderType
from runner.engine_pkg.result import build_indicator_series
from runner.engines._shared import bar_price
from runner.engines.base import BacktestConfig
from tests.helpers import with_zero_fees

# ─── serialization helpers (same shape as test_engine_merged_row_lazy) ────────


def _plain(obj):
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _plain(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Inf" if obj > 0 else "-Inf"
    return obj


def _dump(result) -> dict:
    return {
        "trades": _plain(result.trades),
        "equity": _plain(
            [(getattr(p, "time", None), getattr(p, "equity", None))
             for p in result.equity_curve]
        ),
        "stats": _plain(result.stats),
        "drawings": _plain(result.drawings),
        "indicators": _plain(result.indicators),
        "meta": {
            key: value
            for key, value in _plain(result.meta).items()
            if key not in ("id", "created_at")  # new for every run
        },
    }


def _clone_orders(orders: list[Order] | None) -> list[Order] | None:
    if not orders:
        return None
    import copy

    return [copy.deepcopy(o) for o in orders]


def _run_engine(
    cfg: BacktestConfig,
    eager: bool,
    data: pd.DataFrame,
    strategy,
    *,
    intrabar: pd.DataFrame | None = None,
    pending_orders: list[Order] | None = None,
) -> tuple[dict, list, list]:
    """Run once; return (dump, log records, python warnings)."""
    eng = TradeEngine(cfg, symbol="TEST", intrabar_data=intrabar)
    eng._eager_signal_rows = eager
    if pending_orders:
        eng.pending_orders.extend(pending_orders)
    records: list[logging.LogRecord] = []

    class _Grab(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Grab(level=logging.WARNING)
    engine_logger = logging.getLogger("runner.engine_pkg.trading_engine")
    engine_logger.addHandler(handler)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = eng.run(data, strategy)
    finally:
        engine_logger.removeHandler(handler)
    return (
        _dump(result),
        [(r.levelname, r.getMessage()) for r in records],
        [(str(w.category.__name__), str(w.message)) for w in caught],
    )


def _pair(
    data: pd.DataFrame,
    strategy,
    cfg: BacktestConfig,
    *,
    intrabar: pd.DataFrame | None = None,
    pending_orders: list[Order] | None = None,
) -> tuple:
    """Run lazy (fast rows) and eager (reference pandas) paths."""
    lazy_dump, lazy_logs, lazy_warn = _run_engine(
        cfg, False, data, strategy, intrabar=intrabar,
        pending_orders=_clone_orders(pending_orders),
    )
    eager_dump, eager_logs, eager_warn = _run_engine(
        cfg, True, data, strategy, intrabar=intrabar,
        pending_orders=_clone_orders(pending_orders),
    )
    return (
        lazy_dump, eager_dump, lazy_logs, eager_logs, lazy_warn, eager_warn
    )


def _assert_identical(pair) -> None:
    lazy_dump, eager_dump, lazy_logs, eager_logs, lazy_warn, eager_warn = pair
    assert lazy_dump == eager_dump
    assert lazy_logs == eager_logs
    assert lazy_warn == eager_warn


# ─── frames and strategies ────────────────────────────────────────────────────


def _swing_frame(n: int = 160, seed: int = 11) -> pd.DataFrame:
    """Deterministic OHLCV with enough swing for stops, targets and gaps."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    t = np.arange(n, dtype=float)
    close = 100.0 + 10.0 * np.sin(t / 13.0) + 4.0 * np.cos(t / 29.0) \
        + rng.normal(0, 0.15, n)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + np.abs(rng.normal(0, 0.3, n)) + 0.1
    low = np.minimum(open_, close) - np.abs(rng.normal(0, 0.3, n)) - 0.1
    return pd.DataFrame(
        {
            "timestamp": idx,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": 1000.0,
        }
    )


def _signal_frame(
    df: pd.DataFrame,
    *,
    signal_bars: dict[int, dict[str, Any]],
    exit_bars: dict[int, dict[str, Any]] | None = None,
    direction: Any = "LONG",
) -> pd.DataFrame:
    """DataFrame strategy output: sparse entries/exits plus signal columns."""
    out = pd.DataFrame(index=df.index)
    out["entries"] = False
    out["exits"] = False
    if isinstance(direction, (list, tuple, np.ndarray, pd.Series)):
        out["direction"] = pd.Series(direction, index=df.index)
    else:
        out["direction"] = direction
    keys = sorted(
        {key for levels in list(signal_bars.values()) + list((exit_bars or {}).values())
         for key in levels}
    )
    for key in keys:
        out[key] = pd.Series(index=df.index, dtype=object)
    for idx, levels in signal_bars.items():
        out.loc[idx, "entries"] = True
        for key, value in levels.items():
            out.loc[idx, key] = value
    for idx, levels in (exit_bars or {}).items():
        out.loc[idx, "exits"] = True
        for key, value in levels.items():
            out.loc[idx, key] = value
    return out


def _strategy_from(signals: dict[int, dict[str, Any]], **kw):
    def strategy_fn(df: pd.DataFrame, params: dict):
        return _signal_frame(df, signal_bars=signals, **kw)

    return strategy_fn


def _cfg(**overrides: Any) -> BacktestConfig:
    payload: dict[str, Any] = {
        "strategy_name": "fast_rows",
        "symbols": ["TEST"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-02-01",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
    }
    payload.update(overrides)
    return BacktestConfig(**with_zero_fees(payload))


def _entry(levels: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    fields = {"sl_price": 95.0, "take_profit": 106.0}
    fields.update(levels or {})
    fields.update(extra)
    return fields


# ─── scenario matrix ──────────────────────────────────────────────────────────


def _scenario_long_market() -> tuple:
    data = _swing_frame()
    signals = {
        i: _entry({"sl_price": float(data.iloc[i]["low"]) - 1.0,
                   "take_profit": float(data.iloc[i]["high"]) + 1.0})
        for i in (10, 45, 80, 115)
    }
    exits = {i + 7: {} for i in (10, 45, 80, 115)}
    return data, _strategy_from(signals, exit_bars=exits), _cfg(), None, None


def _scenario_short() -> tuple:
    data = _swing_frame(seed=23)
    signals = {
        i: _entry({"sl_price": float(data.iloc[i]["high"]) + 1.0,
                   "take_profit": float(data.iloc[i]["low"]) - 1.0})
        for i in (15, 60, 105)
    }
    exits = {i + 6: {} for i in (15, 60, 105)}
    direction = pd.Series(
        ["SHORT" if i in (15, 60, 105) else "LONG" for i in range(len(data))]
    )
    return data, _strategy_from(signals, exit_bars=exits, direction=direction), _cfg(), None, None


def _scenario_both_directions() -> tuple:
    data = _swing_frame(seed=31)
    signals = {
        i: _entry({"sl_price": float(data.iloc[i]["low"]) - 0.8,
                   "take_profit": float(data.iloc[i]["high"]) + 0.8})
        for i in (8, 40, 72, 104, 136)
    }
    direction = pd.Series(
        ["SHORT" if j % 2 else "LONG" for j in range(len(data))]
    )
    exits = {i + 5: {} for i in (8, 40, 72, 104, 136)}
    return data, _strategy_from(signals, exit_bars=exits, direction=direction), _cfg(), None, None


def _scenario_partial_targets() -> tuple:
    data = _swing_frame(seed=37)
    signals = {
        i: _entry(
            {
                "sl_price": float(data.iloc[i]["low"]) - 0.7,
                "tp1": float(data.iloc[i]["high"]) + 0.4,
                "tp2": float(data.iloc[i]["high"]) + 1.2,
                "tp1_pct": 0.4,
                "tp2_pct": 0.6,
            }
        )
        for i in (12, 55, 98)
    }
    exits = {i + 9: {} for i in (12, 55, 98)}
    return data, _strategy_from(signals, exit_bars=exits), _cfg(), None, None


def _scenario_pending_entries() -> tuple:
    data = _swing_frame(seed=41)
    close = data["close"]
    signals = {
        5: _entry({"entry_order_type": "limit", "entry_price": float(close.iloc[5]) - 2.0,
                   "entry_expiry_bars": 20,
                   "sl_price": 90.0, "take_profit": 112.0}),
        30: _entry({"entry_order_type": "stop", "entry_stop": float(close.iloc[30]) + 2.0,
                    "sl_price": 90.0, "take_profit": 112.0}),
        60: _entry({"entry_order_type": "limit", "entry_price": float(close.iloc[60]) - 1.0,
                    "entry_expiry_time": "2024-01-05T00:00:00+00:00",
                    "sl_price": 90.0, "take_profit": 112.0}),
        90: _entry({"entry_order_type": "stop", "entry_price": float(close.iloc[90]) + 1.5,
                    "sl_price": 90.0, "take_profit": 112.0}),
    }
    exits = {i + 10: {} for i in (5, 30, 60, 90)}
    stop_limit = Order(
        symbol="TEST", direction="LONG", order_type=OrderType.STOP_LIMIT,
        created_index=0, created_time="2024-01-01T00:00:00+00:00",
        quantity=0.5, stop_price=float(close.iloc[0]) + 1.0,
        limit_price=float(close.iloc[0]) + 1.2,
        expires_index=40,
        stop_loss=90.0, take_profit_levels=[],
    )
    return data, _strategy_from(signals, exit_bars=exits), _cfg(), None, [stop_limit]


def _scenario_signal_exits() -> tuple:
    data = _swing_frame(seed=43)
    signals = {i: _entry() for i in (10, 40, 70, 100, 130)}
    exits = {
        16: {},
        46: {"exit_order_type": "level", "exit_price": float(data.iloc[46]["close"])},
        76: {},
        106: {"exit_order_type": "level", "exit_price": float(data.iloc[106]["low"]) - 0.2},
        136: {},
    }
    return data, _strategy_from(signals, exit_bars=exits), _cfg(), None, None


def _scenario_loss_breaker() -> tuple:
    data = _swing_frame(seed=47)
    # Close stops and far targets: a run of stopped trades trips the breaker.
    signals = {i: _entry({"sl_price": float(data.iloc[i]["close"]) - 0.4,
                          "take_profit": 500.0})
               for i in range(5, 140, 2)}
    cfg = _cfg(rules={"loss_breaker": {"daily_loss_fraction": 0.02,
                                      "flatten_on_trip": True}})
    return data, _strategy_from(signals), cfg, None, None


def _scenario_spread_col() -> tuple:
    data = _swing_frame(seed=53)
    data["spread"] = 0.4
    signals = {i: _entry() for i in (10, 45, 80, 115)}
    exits = {i + 6: {} for i in (10, 45, 80, 115)}
    cfg = _cfg(parameters={"fees": "zero", "slippage": "none",
                           "spread_price_col": "spread"})
    return data, _strategy_from(signals, exit_bars=exits), cfg, None, None


def _scenario_bid_ask() -> tuple:
    data = _swing_frame(seed=59)
    for name in ("open", "high", "low", "close"):
        data[f"ask_{name}"] = data[name] + 0.5
    # Shorts included: their stops and targets trigger on the ask side.
    direction = pd.Series("LONG", index=data.index)
    signals = {}
    for j, i in enumerate((10, 30, 50, 70, 90, 110)):
        close = float(data["close"].iloc[i])
        sign = -1.0 if j % 2 else 1.0
        direction.iloc[i] = "SHORT" if j % 2 else "LONG"
        signals[i] = {"sl_price": close - sign * 1.5, "take_profit": close + sign * 1.5}
    return data, _strategy_from(signals, direction=direction), _cfg(), None, None


def _scenario_nan_gaps() -> tuple:
    data = _swing_frame(seed=61)
    rng = np.random.default_rng(5)
    mask = rng.random(len(data)) < 0.08
    data.loc[mask, "high"] = np.nan
    data.loc[mask, "low"] = np.nan
    close_mask = rng.random(len(data)) < 0.03
    data.loc[close_mask, "close"] = np.nan
    signals = {i: _entry() for i in (10, 45, 80, 115)}
    exits = {i + 6: {} for i in (10, 45, 80, 115)}
    return data, _strategy_from(signals, exit_bars=exits), _cfg(), None, None


def _scenario_warmup() -> tuple:
    data = _swing_frame(seed=67)
    signals = {i: _entry() for i in range(5, 150, 12)}
    exits = {i + 6: {} for i in range(5, 150, 12)}
    cfg = _cfg(warmup_start="2024-01-01", start_date="2024-01-03")
    return data, _strategy_from(signals, exit_bars=exits), cfg, None, None


def _scenario_intrabar() -> tuple:
    """1m intrabar where one bar trades through BOTH stop and target."""
    idx = pd.date_range("2024-01-01", periods=8, freq="1h", tz="UTC")
    data = pd.DataFrame(
        {
            "timestamp": idx,
            "open": [100.0] * 8,
            "high": [100.2, 100.2, 106.0, 100.2, 100.2, 100.2, 100.2, 100.2],
            "low": [99.8, 99.8, 94.0, 99.8, 99.8, 99.8, 99.8, 99.8],
            "close": [100.0] * 8,
            "volume": [1000.0] * 8,
        }
    )
    intrabar = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01 02:00", periods=4,
                                       freq="15min", tz="UTC"),
            "open": [100.0, 100.2, 105.5, 96.0],
            "high": [100.4, 106.0, 105.8, 96.0],
            "low": [99.6, 100.0, 94.5, 95.5],
            "close": [100.2, 105.5, 96.0, 95.8],
            "volume": [100.0] * 4,
        }
    )

    def strategy(df, params):
        entries = pd.Series(False, index=df.index)
        entries.iloc[0] = True
        exits = pd.Series(False, index=df.index)
        exits.iloc[7] = True
        idx2 = df.index
        ind = {
            "direction": pd.Series("LONG", index=idx2),
            "sl_price": pd.Series(np.nan, index=idx2),
            "tp_price": pd.Series(np.nan, index=idx2),
        }
        ind["sl_price"].iloc[0] = 95.0
        ind["tp_price"].iloc[0] = 105.0
        return entries, exits, ind, []

    cfg = _cfg(modeling_resolution="15m")
    return data, strategy, cfg, intrabar, None


def _scenario_last_bar() -> tuple:
    """Entry on the final bar (unfilled market order) + exit on the final bar
    (deferred to the end-of-data close) + pending order expiring at end."""
    data = _swing_frame(n=30, seed=71)
    signals = {
        28: _entry(),
        29: {},
    }
    exits = {29: {}}
    return data, _strategy_from(signals, exit_bars=exits), _cfg(), None, None


def _scenario_random(seed: int) -> tuple:
    """Seeded random signals mixing directions, entry types and exits."""
    rng = np.random.default_rng(seed)
    data = _swing_frame(n=200, seed=seed + 100)
    signal_bars: dict[int, dict[str, Any]] = {}
    exit_bars: dict[int, dict[str, Any]] = {}
    direction = pd.Series(index=data.index, dtype=object)
    direction[:] = "LONG"
    bars = sorted(rng.choice(range(5, 190), size=14, replace=False).tolist())
    for j, i in enumerate(bars):
        direction.iloc[i] = "SHORT" if j % 3 == 2 else "LONG"
        fields: dict[str, Any] = {
            "sl_price": float(data.iloc[i]["low"]) - 0.5,
            "take_profit": float(data.iloc[i]["high"]) + 0.5,
        }
        r = rng.random()
        if r < 0.3:
            fields["entry_order_type"] = "limit"
            fields["entry_price"] = float(data.iloc[i]["close"]) * 0.99
            fields["entry_expiry_bars"] = int(rng.integers(3, 15))
        elif r < 0.5:
            fields["entry_order_type"] = "stop"
            fields["entry_price"] = float(data.iloc[i]["close"]) * 1.01
        signal_bars[i] = fields
        if j % 2 == 0:
            exit_bars[i + int(rng.integers(2, 8))] = {}
        if j % 5 == 4:
            # partial-target variant on some entries
            signal_bars[i]["tp1"] = float(data.iloc[i]["high"]) + 0.3
            signal_bars[i]["tp1_pct"] = 0.5
            signal_bars[i].pop("take_profit", None)
    return (
        data,
        _strategy_from(signal_bars, exit_bars=exit_bars, direction=direction),
        _cfg(),
        None,
        None,
    )


SCENARIOS = {
    "long_market": _scenario_long_market,
    "short": _scenario_short,
    "both_directions": _scenario_both_directions,
    "partial_targets": _scenario_partial_targets,
    "pending_entries": _scenario_pending_entries,
    "signal_exits": _scenario_signal_exits,
    "loss_breaker": _scenario_loss_breaker,
    "spread_col": _scenario_spread_col,
    "bid_ask": _scenario_bid_ask,
    "nan_gaps": _scenario_nan_gaps,
    "warmup": _scenario_warmup,
    "intrabar": _scenario_intrabar,
    "last_bar": _scenario_last_bar,
    "random_1": lambda: _scenario_random(101),
    "random_2": lambda: _scenario_random(202),
    "random_3": lambda: _scenario_random(303),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_lazy_and_eager_runs_identical(name: str):
    data, strategy, cfg, intrabar, pending = SCENARIOS[name]()
    pair = _pair(data, strategy, cfg, intrabar=intrabar,
                 pending_orders=pending)
    _assert_identical(pair)
    # A scenario that trades nothing would prove nothing.
    assert pair[0]["trades"]


def test_loss_breaker_scenario_trips():
    data, strategy, cfg, _, _ = SCENARIOS["loss_breaker"]()
    engine = TradeEngine(cfg, symbol="TEST")
    engine.run(data, strategy)
    assert engine._loss_breaker_trips > 0


def test_signal_exit_fill_close_mode_identical():
    """``signal_exit_fill="close"`` exercises the same-bar exit path."""
    data, strategy, _, intrabar, pending = _scenario_signal_exits()
    cfg2 = _cfg(signal_exit_fill="close")
    pair = _pair(data, strategy, cfg2, intrabar=intrabar,
                 pending_orders=pending)
    _assert_identical(pair)


def test_fast_row_path_actually_engaged():
    """Guard against a vacuous pass: the lazy run must really use BarRow."""
    data, strategy, cfg, _intrabar, _pending = _scenario_long_market()
    engine = TradeEngine(cfg, symbol="TEST")
    engine._eager_signal_rows = False
    engine.run(data, strategy)
    assert engine._bar_row_source is not None


def test_loop_reads_every_bar_through_the_fast_row(monkeypatch):
    """The loop itself must use the fast rows, not only build their source."""
    data, strategy, cfg, _, _ = _scenario_long_market()
    served: list[int] = []
    passed: list[int] = []
    original = BarRowSource.row
    original_pass = TradeEngine._pass_quiet_bars

    def _spy(self, i):
        served.append(i)
        return original(self, i)

    def _spy_pass(self, quiet, start, end):
        passed.extend(range(start, end))
        return original_pass(self, quiet, start, end)

    monkeypatch.setattr(BarRowSource, "row", _spy)
    monkeypatch.setattr(TradeEngine, "_pass_quiet_bars", _spy_pass)
    TradeEngine(cfg, symbol="TEST").run(data, strategy)
    # Every bar exactly once: read through a fast row, or passed as quiet.
    assert served
    assert sorted(served + passed) == list(range(len(data)))
    # The reference run of every comparison here must not use them at all.
    served.clear()
    passed.clear()
    reference = TradeEngine(cfg, symbol="TEST")
    reference._eager_signal_rows = True
    reference.run(data, strategy)
    assert served == []
    assert passed == []
    assert reference._bar_row_source is None


def test_duplicate_signal_columns_same_outcome():
    """A strategy frame that names a column twice goes through pandas' own merge."""
    data, strategy, cfg, _, _ = _scenario_long_market()

    def _duplicated(df, params):
        out = strategy(df, params)
        return pd.concat([out, pd.DataFrame({"note": 1.0}, index=df.index),
                          pd.DataFrame({"note": 2.0}, index=df.index)], axis=1)

    def _outcome(eager):
        try:
            return _run_engine(cfg, eager, data, _duplicated)
        except Exception as exc:
            return type(exc), str(exc)

    assert _outcome(False) == _outcome(True)
    engine = TradeEngine(cfg, symbol="TEST")
    engine._signals_frame = _duplicated(data, {})
    source = engine._build_bar_row_source(data)
    assert source is not None
    assert source.signals_unique is False


@pytest.mark.parametrize(
    "wrong",
    [lambda s: s.to_numpy().astype("float32"), lambda s: s.to_numpy() + 1.0],
    ids=["other_type", "other_value"],
)
def test_unfaithful_column_keeps_the_pandas_rows(monkeypatch, wrong):
    """A column array that disagrees with ``iloc`` on row 0 is refused, and the
    run then falls back to pandas rows with the same result."""
    data, strategy, cfg, _, _ = _scenario_long_market()
    expected = _run_engine(cfg, True, data, strategy)
    original = BarRowSource._column_values

    def _values(series):
        return wrong(series) if series.name == "close" else original(series)

    monkeypatch.setattr(BarRowSource, "_column_values", staticmethod(_values))
    with pytest.raises(UnsupportedFrameError, match="close"):
        BarRowSource(data, ask_columns=(), signals_unique=True)
    assert _run_engine(cfg, False, data, strategy) == expected


# ─── corrupt cells: identical refusal text on both paths ─────────────────────


def _corrupt_frame(cell: Any, column: str = "close") -> pd.DataFrame:
    data = _swing_frame(n=20, seed=3)
    data[column] = data[column].astype(object)
    data.loc[7, column] = cell
    return data


def _holding_strategy(df: pd.DataFrame, params: dict):
    """Long from bar 3 with far levels: every later bar reads its OHLC cells."""
    return _signal_frame(
        df, signal_bars={2: {"sl_price": 10.0, "take_profit": 900.0}}
    )


@pytest.mark.parametrize(
    "cell,column",
    [
        (True, "close"),
        (np.inf, "close"),
        ("abc", "close"),
        (None, "close"),
        (True, "high"),
        (np.inf, "high"),
        ("abc", "open"),
        (None, "low"),
    ],
)
def test_corrupt_bar_cell_same_error(cell: Any, column: str):
    data = _corrupt_frame(cell, column)
    cfg = _cfg()
    errors = []
    for eager in (False, True):
        engine = TradeEngine(cfg, symbol="TEST")
        engine._eager_signal_rows = eager
        try:
            engine.run(data, _holding_strategy)
        except Exception as exc:  # noqa: BLE001 - comparing exact refusal
            errors.append((type(exc).__name__, str(exc)))
        else:
            errors.append(("NO_ERROR", ""))
    assert errors[0] == errors[1]
    assert errors[0][0] != "NO_ERROR"


def test_corrupt_signal_level_same_error():
    """A boolean signal level must refuse with identical text both paths —
    this reads through the merged row."""
    data = _swing_frame(n=30, seed=5)
    signals = {3: {"sl_price": True, "take_profit": 110.0}}
    cfg = _cfg()
    errors = []
    for eager in (False, True):
        engine = TradeEngine(cfg, symbol="TEST")
        engine._eager_signal_rows = eager
        try:
            engine.run(data, _strategy_from(signals))
        except Exception as exc:  # noqa: BLE001
            errors.append((type(exc).__name__, str(exc)))
        else:
            errors.append(("NO_ERROR", ""))
    assert errors[0] == errors[1]
    assert errors[0][0] != "NO_ERROR"


# ─── BarRow / MergedRow unit tests vs real pandas ─────────────────────────────


def _mixed_frame() -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=4, freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": idx,
            "open": [1.5, 2.5, np.nan, 4.5],
            "high": np.array([2.0, 3.0, 4.0, 5.0], dtype="float32"),
            "low": [0.5, 1.5, 2.5, 3.5],
            "close": [1.0, 2.0, 3.0, 4.0],
            "volume": [10, 20, 30, 40],
            "flag": [True, False, True, False],
            "note": pd.Series(["a", None, "c", "d"], dtype=object),
            "nullable": pd.array([1, pd.NA, 3, 4], dtype="Int64"),
            "boolnull": pd.array([True, pd.NA, False, True], dtype="boolean"),
            "string": pd.array(["x", "y", pd.NA, "z"], dtype="string"),
            "cat": pd.Categorical(["p", "q", "p", "q"]),
        }
    )


def test_bar_row_matches_series_cells():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    for i in range(len(frame)):
        series = frame.iloc[i]
        row = source.row(i)
        assert row.name == series.name
        assert list(row.index) == list(series.index)
        assert list(row.index) == list(frame.columns)
        for column in frame.columns:
            expected = series[column]
            actual = row[column]
            assert type(actual) is type(expected)
            if pd.isna(expected) and pd.isna(actual):
                continue
            assert actual == expected
            assert repr(actual) == repr(expected)
        # .get / in / items parity
        for column in frame.columns:
            assert repr(row.get(column)) == repr(series.get(column))
            assert (column in row) == (column in series)
        assert dict(row.items()).keys() == dict(series.items()).keys()
        for (k1, v1), (k2, v2) in zip(row.items(), series.items(), strict=False):
            assert k1 == k2
            assert type(v1) is type(v2)
            assert repr(v1) == repr(v2)
        assert repr(list(row)) == repr(list(series))
        assert len(row) == len(series)
        assert row["timestamp"] is series["timestamp"] or row["timestamp"] == series["timestamp"]
        assert isinstance(row["timestamp"], pd.Timestamp)


def test_bar_row_missing_key_behaviour():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    row = source.row(0)
    series = frame.iloc[0]
    with pytest.raises(KeyError):
        row["nope"]
    with pytest.raises(KeyError):
        series["nope"]
    assert row.get("nope") is None
    assert row.get("nope", 7) == 7
    assert "nope" not in row
    assert "nope" not in series


def test_bar_row_source_rejects_duplicate_columns():
    frame = _mixed_frame()
    dup = frame.copy()
    dup.columns = ["timestamp", "open", "high", "low", "close", "volume",
                   "flag", "note", "nullable", "boolnull", "string", "open"]
    assert not dup.columns.is_unique
    with pytest.raises(UnsupportedFrameError):
        BarRowSource(dup, ask_columns=(), signals_unique=True)


def _assert_merged_equal(row, other, merged):
    """Element-wise parity with a real ``Series.combine_first`` result."""
    assert isinstance(merged, MergedRow)
    expected = row._to_series().combine_first(other)
    assert list(merged.index) == list(expected.index)
    assert merged.name == expected.name
    assert len(merged) == len(expected)
    for key in expected.index:
        ev = expected[key]
        av = merged[key]
        assert type(av) is type(ev), f"{key}: {av!r} vs {ev!r}"
        if pd.isna(ev) and pd.isna(av):
            # pandas preserves the missing value's own spelling
            # (None vs NaN vs NA vs NaT) — repr pins it exactly.
            assert repr(av) == repr(ev), f"{key}: {av!r} vs {ev!r}"
            continue
        assert av == ev, f"{key}: {av!r} vs {ev!r}"


def _signal_series(df_index, **cols) -> pd.Series:
    sig = pd.DataFrame(index=df_index)
    for key, values in cols.items():
        sig[key] = values
    return sig.iloc[len(sig) // 2]


def test_merged_row_parity_across_signal_dtypes():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    idx = frame.index
    variants = {
        "float64": {"close": pd.Series([9.9] * 4), "extra": pd.Series([1.5] * 4),
                    "nanfill": pd.Series([np.nan] * 4)},
        "object": {"close": pd.Series([7.7] * 4, dtype=object),
                   "note": pd.Series(["sig"] * 4, dtype=object),
                   "nothing": pd.Series([None] * 4, dtype=object)},
        "bool_only": {},
        "mixed_object": {"stop_loss": pd.Series([True, np.nan, "x", None], dtype=object),
                         "tp_price": pd.Series([1.0, 2.0, np.nan, 4.0])},
        "ints": {"count": pd.Series([1, 2, 3, 4]), "flag2": pd.Series([True] * 4)},
        "timestamps": {"when": pd.Series(pd.date_range("2025", periods=4, tz="UTC"))},
    }
    for cols in variants.values():
        sig_frame = pd.DataFrame(index=idx)
        for key, values in cols.items():
            sig_frame[key] = values
        for i in (0, 2, 3):
            other = sig_frame.iloc[i]
            row = source.row(i)
            merged = row.combine_first(other)
            _assert_merged_equal(row, other, merged)


def test_merged_row_nan_and_none_fills():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    idx = frame.index
    sig = pd.DataFrame(index=idx)
    sig["open"] = pd.Series([np.nan, 8.0, 7.5, 9.0])  # fills the NaN bar cell of row 2
    sig["note"] = pd.Series(["w", "x", "y", "z"], dtype=object)  # fills the None of row 1
    sig["close"] = pd.Series([5.0, np.nan, 6.0, np.nan])
    sig["newcol"] = pd.Series([None, "s", np.nan, 3.0], dtype=object)
    sig["entries"] = [True, False, True, False]
    sig["exits"] = [False, False, False, True]
    for i in range(4):
        other = sig.iloc[i]
        row = source.row(i)
        _assert_merged_equal(row, other, row.combine_first(other))
    assert source.row(2).combine_first(sig.iloc[2])["open"] == 7.5
    assert source.row(1).combine_first(sig.iloc[1])["note"] == "x"


def test_merged_row_empty_other():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    row = source.row(1)
    merged = row.combine_first(pd.Series())
    _assert_merged_equal(row, pd.Series(dtype=object), merged)


def test_merged_row_falls_back_for_nonunique_signal_columns():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=False)
    row = source.row(0)
    other = pd.Series({"x": 1.0})
    merged = row.combine_first(other)
    assert isinstance(merged, pd.Series)
    expected = frame.iloc[0].combine_first(other)
    assert merged.equals(expected)


def test_merged_row_falls_back_for_non_object_bar_row():
    """An all-float64 frame (no timestamp) gives a non-object row dtype —
    ``combine_first`` must use real pandas (dtype coercion is unproven)."""
    frame = pd.DataFrame({"a": [1.5, 2.5], "b": [3.5, 4.5]})
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    assert source.row_is_object is False
    row = source.row(0)
    other = pd.Series({"a": np.nan, "c": 9.0})
    merged = row.combine_first(other)
    assert isinstance(merged, pd.Series)
    assert merged.equals(frame.iloc[0].combine_first(other))


def test_merged_row_has_ask_columns():
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=("ask_open",), signals_unique=True)
    row = source.row(0)
    assert row.has_ask_columns() is False
    sig = pd.DataFrame(index=frame.index)
    sig["ask_open"] = [1.0] * 4
    merged = row.combine_first(sig.iloc[0])
    assert merged.has_ask_columns() is True


# ─── signal rows read column by column ────────────────────────────────────────


def _signals_for(frame: pd.DataFrame) -> pd.DataFrame:
    """Colliding, new, missing and extension cells, as a strategy may publish them."""
    return pd.DataFrame(
        {
            "entries": [True, False, True, False],
            "exits": [False, True, False, True],
            "open": [np.nan, 8.0, 7.5, 9.0],
            "note": pd.Series(["w", "x", None, "z"], dtype=object),
            "sl_price": [1.5, np.nan, 3.5, -0.0],
            "count": [1, 2, 3, 4],
            "when": pd.date_range("2025", periods=4, tz="UTC"),
            "naive": pd.to_datetime(["2025-01-01", None, "2025-01-03", None]),
            "level": pd.Series([True, np.nan, "x", None], dtype=object),
            "nullable": pd.array([7, 8, pd.NA, 9], dtype="Int64"),
            "text": pd.array(["a", pd.NA, "c", "d"], dtype="string"),
            "small": np.array([0.1, 0.2, 0.3, 0.4], dtype="float32"),
        },
        index=frame.index,
    )


def test_signal_row_matches_pandas_merge():
    frame = _mixed_frame()
    signals = _signals_for(frame)
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    source.attach_signals(signals)
    for i in range(len(frame)):
        _assert_merged_equal(source.row(i), signals.iloc[i], source.signal_row(i))


def _without_rows(frame: pd.DataFrame) -> pd.DataFrame:
    return _signals_for(frame).iloc[:0]


def _one_dtype(frame: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({"entries": [True] * 4, "exits": [False] * 4}, index=frame.index)


def _twice(frame: pd.DataFrame) -> pd.DataFrame:
    return pd.concat([_signals_for(frame)] * 2, axis=1)


@pytest.mark.parametrize("build", [_without_rows, _one_dtype, _twice])
def test_signal_row_leaves_other_frames_to_pandas(build):
    frame = _mixed_frame()
    signals = build(frame)
    source = BarRowSource(frame, ask_columns=(), signals_unique=signals.columns.is_unique)
    source.attach_signals(signals)
    assert source.signal_row(0) is None


def test_signal_row_leaves_a_plain_number_bar_row_to_pandas():
    frame = pd.DataFrame({"a": [1.5, 2.5, 3.5, 4.5]})
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    source.attach_signals(_signals_for(frame))
    assert source.signal_row(0) is None


def test_signal_row_leaves_an_array_cell_to_pandas():
    frame = _mixed_frame()
    frame["note"] = pd.Series(["a", [1, 2], "c", "d"], dtype=object)
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    source.attach_signals(_signals_for(frame))
    assert source.signal_row(0) is not None
    assert source.signal_row(1) is None


def test_unfaithful_signal_column_is_left_to_pandas(monkeypatch):
    frame = _mixed_frame()
    source = BarRowSource(frame, ask_columns=(), signals_unique=True)
    reversed_cells = staticmethod(lambda s: s.to_numpy(dtype=object, copy=True)[::-1])
    monkeypatch.setattr(BarRowSource, "_column_values", reversed_cells)
    source.attach_signals(_signals_for(frame))
    assert source.signal_row(0) is None


def test_engine_takes_signal_rows_from_the_columns(monkeypatch):
    """Signal bars do not build pandas rows, and the trades stay the same."""
    data, strategy, cfg, _, _ = _scenario_long_market()
    expected = _run_engine(cfg, True, data, strategy)
    served: list[int] = []
    original = BarRowSource.signal_row

    def _spy(self, i):
        merged = original(self, i)
        assert merged is not None
        served.append(i)
        return merged

    def _no_pandas(self, other):
        raise AssertionError("a pandas signal row was merged")

    monkeypatch.setattr(BarRowSource, "signal_row", _spy)
    monkeypatch.setattr(BarRow, "combine_first", _no_pandas)
    assert _run_engine(cfg, False, data, strategy) == expected
    assert served


# ─── column-wise timestamp text and the float price cell ──────────────────────


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_iso_utc_column_matches_scalar(unit: str):
    values = pd.Series(
        pd.to_datetime(
            ["1969-12-31T23:59:59Z", "2024-02-29T00:00:00Z", "2024-12-31T23:59:59Z"]
        ).as_unit(unit)
    )
    assert iso_utc_column(values) == [to_iso_utc(v) for v in values]


def test_iso_utc_column_at_the_ends_of_the_calendar():
    values = pd.Series(
        pd.DatetimeIndex(np.array(["0001-01-01", "9999-12-31T23:59:59"], "M8[s]"), tz="UTC")
    )
    assert iso_utc_column(values) == [to_iso_utc(v) for v in values]


@pytest.mark.parametrize(
    "values",
    [
        pd.to_datetime(["2024-01-01T00:00:00.5Z", "2024-01-01T00:00:01.0Z"]),
        pd.to_datetime(["2024-01-01T00:00:00Z", None]),
        pd.to_datetime(["2024-01-01T00:00:00"]),
        pd.to_datetime(["2024-01-01T00:00:00+02:00"]),
        ["2024-01-01T00:00:00Z"],
    ],
    ids=["sub_second", "missing", "naive", "other_zone", "text"],
)
def test_iso_utc_column_declines_what_it_cannot_prove(values):
    assert iso_utc_column(pd.Series(values)) is None


def test_sub_second_run_identical():
    """Sub-second bars use the per-value timestamp text on both paths."""
    data, strategy, cfg, _, _ = _scenario_long_market()
    data["timestamp"] += pd.to_timedelta(np.arange(len(data)) % 3 * 250, unit="ms")
    pair = _pair(data, strategy, cfg)
    _assert_identical(pair)
    assert any("." in point[0] for point in pair[0]["equity"])


@pytest.mark.parametrize("kind", [float, np.float64])
def test_bar_price_float_cells(kind):
    price = bar_price({"close": kind(1.25)}, "close")
    assert price == 1.25
    assert type(price) is float
    assert math.isnan(bar_price({"close": kind("nan")}, "close"))
    for bad in ("inf", "-inf"):
        row = {"close": kind(bad)}
        with pytest.raises(ValueError, match="close"):
            bar_price(row, "close")


def test_indicator_series_points():
    """Points keep bar order, drop missing values and align on the index."""
    data = _swing_frame(n=4)
    times = [to_iso_utc(ts) for ts in data["timestamp"]]
    series = build_indicator_series(
        {
            "gaps": pd.Series([1.0, np.nan, 3.0, 4.0]),
            "ints": (pd.Series([1, 2], index=[2, 0]), "rsi"),
            "nullable": pd.Series([1, None, 3, 4], dtype="Int64"),
            "empty": pd.Series([np.nan] * 4),
        },
        data,
    )
    points = {s.name: [(p["time"], p["value"]) for p in s.data] for s in series}
    assert {type(value) for named in points.values() for _, value in named} == {float}
    assert points == {
        "gaps": [(times[0], 1.0), (times[2], 3.0), (times[3], 4.0)],
        "ints": [(times[0], 2.0), (times[2], 1.0)],
        "nullable": [(times[0], 1.0), (times[2], 3.0), (times[3], 4.0)],
    }
