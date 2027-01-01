"""``TradeEngine.run`` passes stretches of quiet bars in one step.

The reference is the same engine without a :class:`QuietBars` index, so it walks
every bar. One test also compares with ``_eager_signal_rows = True``, the walk
on real pandas rows, which costs milliseconds per bar.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engine_pkg._quiet_bars import QuietBars
from runner.engines.base import BacktestConfig
from tests.helpers import with_zero_fees
from tests.test_engine_fast_rows import _dump

PRICES = ["open", "high", "low", "close"]


def _frame(bars: int = 3000, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 0.05, bars))
    open_ = np.r_[close[0], close[:-1]] + rng.normal(0, 0.02, bars)
    wick = np.abs(rng.normal(0, 0.03, (2, bars)))
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-03-02", periods=bars, freq="min", tz="UTC"),
            "open": open_,
            "high": np.maximum(open_, close) + wick[0],
            "low": np.minimum(open_, close) - wick[1],
            "close": close,
            "volume": 1.0,
        }
    )


def _strategy(side: str, *, every: int = 200, stop: float = 0.4, target: float = 0.6, order=None):
    def generate_signals(df, params):
        n = len(df)
        position = np.arange(n)
        long = pd.Series(
            position % 2 == 0 if side == "both" else np.full(n, side == "LONG")
        )
        sign = np.where(long, 1.0, -1.0)
        close = df["close"].ffill().bfill()
        signals = {
            "direction": long.map({True: "LONG", False: "SHORT"}),
            "stop_loss": close - sign * stop,
            "take_profit": close + sign * target,
        }
        if order:
            signals[order] = close + sign * (0.05 if order == "entry_stop" else -0.05)
        # An odd period makes "both" alternate its side.
        entries = pd.Series(position % (every | 1) == 5)
        exits = pd.Series(position % (every * 3) == every * 2)
        return entries, exits, signals, []

    return generate_signals


def _config(**overrides) -> BacktestConfig:
    values = {
        "strategy_name": "quiet", "symbols": ["X"], "timeframe": "1m",
        "start_date": "2026-03-02", "end_date": "2026-03-06", "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
    }
    return BacktestConfig(**with_zero_fees({**values, **overrides}))


def _run(frame, strategy, config, *, reference: bool, progress=None, intrabar=None):
    engine = TradeEngine(config, symbol="X", progress_callback=progress, intrabar_data=intrabar)
    if reference:
        engine._build_quiet_bars = lambda *args, **kwargs: None
    return engine.run(frame, strategy)


@pytest.fixture
def passed(monkeypatch):
    """The bars of every stretch the engine passed in one step."""
    stretches: list[range] = []
    original = TradeEngine._pass_quiet_bars

    def record(self, quiet, start, end):
        stretches.append(range(start, end))
        original(self, quiet, start, end)

    monkeypatch.setattr(TradeEngine, "_pass_quiet_bars", record)
    return stretches


def _assert_same(frame, strategy, config, *, trades: bool = True, intrabar=None):
    fast = _run(frame, strategy, config, reference=False, intrabar=intrabar)
    reference = _run(frame, strategy, config, reference=True, intrabar=intrabar)
    assert _dump(fast) == _dump(reference)
    assert bool(fast.trades) is trades
    return fast


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("side", ["LONG", "SHORT", "both"])
@pytest.mark.parametrize("fill", ["next_open", "close"])
def test_same_result_as_walking_every_bar(passed, side, fill, seed):
    _assert_same(_frame(seed=seed), _strategy(side), _config(signal_exit_fill=fill))
    assert sum(map(len, passed)) > 1500


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_same_result_as_the_pandas_walk(side):
    frame, strategy, config = _frame(600), _strategy(side, every=100), _config()
    engine = TradeEngine(config, symbol="X")
    engine._eager_signal_rows = True
    expected = engine.run(frame, strategy)
    assert expected.trades
    assert _dump(_run(frame, strategy, config, reference=False)) == _dump(expected)


@pytest.mark.parametrize("order", ["entry_stop", "entry_limit"])
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_resting_orders_are_checked_on_every_bar(passed, side, order):
    _assert_same(_frame(), _strategy(side, order=order), _config())


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_damaged_bars(passed, side):
    """Missing prices, a hole in the time line, and opens outside high/low."""
    frame = _frame()
    rng = np.random.default_rng(9)
    signal_bars = np.arange(5, len(frame), 201)
    for column in PRICES:
        bars = np.setdiff1d(rng.choice(len(frame), 300, replace=False), [*signal_bars, *signal_bars + 1])
        frame.loc[bars, column] = np.nan
    frame.loc[rng.choice(len(frame), 60, replace=False), "open"] += 1.5
    frame = frame.drop(index=range(1210, 1400)).reset_index(drop=True)
    strategy = _strategy(side, every=300)
    # No exit signal: it could meet an unpriced open, which the engine refuses.
    def without_exits(df, params):
        entries, exits, signals, drawings = strategy(df, params)
        return entries, exits & False, signals, drawings

    frame.loc[strategy(frame, {})[0].shift(1, fill_value=False), "open"] = 100.0
    _assert_same(frame, without_exits, _config())
    assert passed


@pytest.mark.parametrize(
    ("column", "price"), [("low", 99.6), ("open", 99.6), ("high", 100.6), ("open", 100.6)]
)
@pytest.mark.parametrize("bar", [7, 8, 37, 38, 39, 102, 700, 998])
def test_a_touch_of_the_exact_level_ends_the_stretch(passed, column, price, bar):
    """Wherever it lies in the search windows, and also when only the open touches."""
    frame = _frame(1000)
    frame[PRICES] = 100.0
    frame.loc[bar, column] = price
    strategy = _strategy("LONG", every=5000)

    result = _assert_same(frame, strategy, _config())

    # The engine has to look at that bar itself, whatever it then decides.
    assert passed
    assert not any(bar in stretch for stretch in passed)
    if column != "open":
        assert result.trades[0].exits[0].time == frame["timestamp"][bar].isoformat()


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_a_ladder_keeps_its_remaining_targets(passed, side):
    """Each filled target leaves a smaller position with the next target ahead."""
    base = _strategy(side, every=300, stop=0.8)
    sign = 1.0 if side == "LONG" else -1.0

    def laddered(df, params):
        entries, exits, signals, drawings = base(df, params)
        del signals["take_profit"]
        for level, distance in enumerate((0.1, 0.3, 0.9), start=1):
            signals[f"tp{level}"] = df["close"] + sign * distance
        return entries, exits, signals, drawings

    results = [_assert_same(_frame(seed=seed), laddered, _config()) for seed in range(3)]
    assert max(len(trade.exits) for result in results for trade in result.trades) >= 3
    assert sum(map(len, passed)) > 1500


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_replay_minutes_beyond_their_bar_change_nothing(passed, side):
    """Sub-bars are read only on bars that touch a level themselves."""
    minutes = _frame(9000)
    bars = (
        minutes.set_index("timestamp")
        .resample("5min")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .reset_index()
    )
    minutes["high"] += 0.3
    minutes["low"] -= 0.3
    minutes = minutes.drop(index=range(2000, 6000)).reset_index(drop=True)
    config = _config(timeframe="5m", modeling_resolution="1m")
    result = _assert_same(
        bars, _strategy(side, every=60, stop=0.06, target=0.06), config, intrabar=minutes
    )
    assert any("same_bar_priority" in (trade.meta or {}) for trade in result.trades)
    assert sum(map(len, passed)) > 500


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_same_result_with_a_warm_up_window(passed, side):
    """The first signal falls on the first traded bar."""
    start = 510
    frame = _frame(900)
    opened = frame["timestamp"][start].isoformat()
    config = _config(warmup_start="2026-03-02", start_date=opened)

    result = _assert_same(frame, _strategy(side, every=100), config)

    assert result.equity_curve[0].time == opened
    assert result.trades[0].entry_time == frame["timestamp"][start + 1].isoformat()
    assert passed
    assert min(stretch.start for stretch in passed) > start


def test_a_warm_up_close_is_no_mark():
    """The engine cannot open a trade without a close, so this is the class alone."""
    frame = _frame(6)
    frame.loc[2:3, "close"] = np.nan
    warmup = np.arange(6) < 2
    quiet = QuietBars.build(frame, list("abcdef"), np.zeros(6, dtype=bool), warmup)
    position = SimpleNamespace(direction="LONG", entry_price=50.0, remaining_qty=2.0)

    points = quiet.equity_points(2, 5, 1000.0, [position])

    marked = round(1000.0 + (frame["close"][4] - 50.0) * 2.0, 2)
    assert [(p.time, p.equity) for p in points] == [("c", 1000.0), ("d", 1000.0), ("e", marked)]
    assert quiet.mark_after(4, None) is None
    assert quiet.mark_after(4, 7.0) == 7.0
    assert quiet.mark_after(5, 7.0) == frame["close"][4]


def test_progress_messages_stay_the_same():
    frame, strategy, messages = _frame(5000), _strategy("LONG"), {}
    for reference in (False, True):
        seen: list[tuple[float, str]] = []
        _run(frame, strategy, _config(), reference=reference,
             progress=lambda percent, text, seen=seen: seen.append((percent, text)))
        messages[reference] = seen
    assert messages[False] == messages[True]
    assert len(messages[False]) >= 5


@pytest.mark.parametrize("bars", [1, 2, 3])
def test_tiny_frames(bars):
    _assert_same(_frame(bars), _strategy("LONG"), _config(), trades=False)


@pytest.mark.parametrize(
    "case",
    ["ask", "ask_infinite", "infinite", "integer", "spread", "breaker", "sub_second"],
)
def test_unproven_inputs_walk_every_bar(passed, case):
    frame, config = _frame(400), _config()
    if case == "ask":
        for column in ("open", "high"):
            frame[f"ask_{column}"] = frame[column] + 0.01
    elif case == "ask_infinite":
        frame = _two_sided(frame)
        frame.loc[399, "ask_close"] = np.inf
    elif case == "infinite":
        frame.loc[300, "volume"] = np.inf  # not a price: stays allowed
        frame.loc[399, "high"] = np.inf
    elif case == "integer":
        frame["open"] = 100
    elif case == "spread":
        frame["spread"] = 0.01
        config = _config(parameters={"fees": "zero", "slippage": "none", "spread_price_col": "spread"})
    elif case == "breaker":
        config = _config(rules={"loss_breaker": {"max_drawdown_fraction": 0.5}})
    else:
        frame["timestamp"] += pd.Timedelta(milliseconds=250)

    outcomes = []
    for reference in (False, True):
        try:
            outcomes.append(_dump(_run(frame, _strategy("SHORT"), config, reference=reference)))
        except ValueError as error:
            outcomes.append(str(error))
    assert outcomes[0] == outcomes[1]
    assert passed == []


# ─── bid and ask ─────────────────────────────────────────────────────────────


def _two_sided(frame: pd.DataFrame, *, damaged: bool = False) -> pd.DataFrame:
    """The bid frame plus an ask side whose distance changes from price to price."""
    rng = np.random.default_rng(21)
    out = frame.copy()
    for column in PRICES:
        out[f"ask_{column}"] = frame[column] + rng.uniform(0.0, 0.2, len(frame))
    if damaged:
        out.loc[rng.random(len(out)) < 0.05, [f"ask_{column}" for column in PRICES]] = np.nan
        for column in PRICES:
            out.loc[rng.random(len(out)) < 0.01, f"ask_{column}"] = np.nan
            out.loc[rng.random(len(out)) < 0.01, f"ask_{column}"] -= 0.5
    return out


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("side", ["LONG", "SHORT", "both"])
@pytest.mark.parametrize("fill", ["next_open", "close"])
def test_two_sided_prices(passed, side, fill, seed, damaged):
    frame = _two_sided(_frame(seed=seed), damaged=damaged)
    _assert_same(frame, _strategy(side), _config(signal_exit_fill=fill))
    assert sum(map(len, passed)) > len(frame) / 2


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_two_sided_prices_match_the_pandas_walk(side):
    frame = _two_sided(_frame(900), damaged=True)
    fast = _run(frame, _strategy(side), _config(), reference=False)
    engine = TradeEngine(_config(), symbol="X")
    engine._eager_signal_rows = True
    assert _dump(fast) == _dump(engine.run(frame, _strategy(side)))
    assert fast.trades


def test_two_sided_prices_with_damaged_bids(passed):
    frame = _two_sided(_frame(), damaged=True)
    rng = np.random.default_rng(3)
    signal_bars = np.arange(5, len(frame), 201)
    for column in PRICES:
        chosen = rng.choice(len(frame), 90, replace=False)
        bars = np.setdiff1d(chosen, [*signal_bars, *signal_bars + 1])
        frame.loc[bars, column] = np.nan

    def without_exits(df, params):
        entries, exits, signals, drawings = _strategy("SHORT", every=200)(df, params)
        return entries, exits & False, signals, drawings

    _assert_same(frame, without_exits, _config())
    assert passed


def test_an_incomplete_ask_side_has_no_index():
    frame, fired = _two_sided(_frame(50)), np.zeros(50, dtype=bool)
    assert QuietBars.build(frame, ["t"] * 50, fired, None) is not None
    for other in (frame.drop(columns="ask_close"), frame.rename(columns={"ask_low": "ASK_LOW"})):
        assert QuietBars.build(other, ["t"] * 50, fired, None) is None


@pytest.mark.parametrize(
    "direction, column, price, ends",
    [
        ("LONG", "low", 90.0, True), ("LONG", "high", 110.0, True), ("LONG", "open", 90.0, True),
        ("LONG", "ask_low", 90.0, False), ("LONG", "ask_high", 110.0, False),
        ("LONG", "ask_open", np.nan, False),
        ("SHORT", "ask_low", 90.0, True), ("SHORT", "ask_high", 110.0, True),
        ("SHORT", "ask_open", 90.0, True), ("SHORT", "ask_open", 110.0, True),
        ("SHORT", "low", 90.0, False), ("SHORT", "high", 110.0, False),
        ("SHORT", "ask_open", np.nan, True), ("SHORT", "ask_close", np.nan, True),
    ],
)
@pytest.mark.parametrize("protected", [True, False])
def test_each_direction_is_watched_on_its_own_side(direction, column, price, ends, protected):
    names = [*PRICES, *(f"ask_{name}" for name in PRICES)]
    frame = pd.DataFrame({name: np.full(100, 100.0) for name in names})
    frame.loc[60, column] = price
    quiet = QuietBars.build(frame, ["t"] * 100, np.zeros(100, dtype=bool), None)
    down, up = (90.0, 110.0) if protected else (None, None)
    stop, target = (down, up) if direction == "LONG" else (up, down)
    position = SimpleNamespace(
        direction=direction, stop_loss=stop,
        take_profit_levels=[{"price": target}] if protected else [],
    )
    # Without levels only a quote the engine has to derive can end the stretch.
    ends = ends and (protected or np.isnan(price))
    assert quiet.stretch_end(0, 99, [position]) == (60 if ends else 99)


@pytest.mark.parametrize("step", ["_check_stops", "_fill_pending_orders", "_update_equity"])
def test_a_replaced_bar_step_still_sees_every_bar(passed, step):
    """Quiet means quiet for the engine's own steps, not for somebody else's."""
    frame, calls = _frame(300), []

    class Counting(TradeEngine):
        pass

    def count(self, *args, **kwargs):
        calls.append(1)
        return getattr(TradeEngine, step)(self, *args, **kwargs)

    setattr(Counting, step, count)
    Counting(_config(), symbol="X").run(frame, _strategy("LONG"))
    assert len(calls) >= len(frame)
    assert passed == []


def test_stretch_end_stops_at_the_first_signal_or_limit():
    frame = _frame(50)
    fired = np.zeros(50, dtype=bool)
    fired[[20, 40]] = True
    quiet = QuietBars.build(frame, ["t"] * 50, fired, None)
    assert [quiet.stretch_end(i, 49, []) for i in (0, 20, 21, 41)] == [20, 20, 40, 49]
    assert quiet.stretch_end(0, 10, []) == 10
