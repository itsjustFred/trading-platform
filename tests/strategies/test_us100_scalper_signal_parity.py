"""Old versus new ``generate_signals`` of us100_scalper: every output must be equal.

The bar loop reads and writes arrays instead of one pandas cell at a time.
"""

from __future__ import annotations

import importlib

import numpy as np
import pandas as pd
import pytest

from tests.strategies import parity_common as pc

OLD = pc.load_frozen("old_us100_scalper")
NEW = importlib.import_module("strategies.us100_scalper.us100_scalper")

#: Levels of 0.12 / 0.10 / 0.12 points on prices around 100.
PARAMS = {"reference_price": 100.0}


def _frame(freq: str = "5min", days: int = 14, seed: int = 1, end_hour: int = 24, step=0.06):
    start = pd.Timestamp("2024-03-04", tz="America/New_York")
    stamps = pd.date_range(start, start + pd.Timedelta(days=days), freq=freq, inclusive="left")
    stamps = stamps[(stamps.dayofweek < 5) & (stamps.hour < end_hour)]
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0.002, step, len(stamps)))
    open_ = np.r_[close[:1], close[:-1]]
    return pd.DataFrame(
        {
            "timestamp": stamps.tz_convert("UTC"),
            "open": open_,
            "high": np.maximum(open_, close) + 0.03,
            "low": np.minimum(open_, close) - 0.03,
            "close": close,
            "volume": 1.0,
        }
    )


def _compare(df: pd.DataFrame, params: dict = PARAMS):
    old, new = OLD.generate_signals(df.copy(), params), NEW.generate_signals(df.copy(), params)
    pc.assert_signal_outputs_equal(old, new)
    return new


def _reasons(output) -> set[str]:
    return set(output[2]["exit_reason"].dropna())


def test_all_day_frames_reach_every_kind_of_exit() -> None:
    reasons: set[str] = set()
    for seed in range(6):
        for freq in ("1min", "5min", "15min"):
            output = _compare(_frame(freq, seed=seed, days=7 if freq == "1min" else 14))
            assert output[0].any()
            reasons |= _reasons(output)
    assert {"stop_loss", "time_exit_eod"} <= reasons


@pytest.mark.parametrize("params", [
    {"reference_price": 100.0, "stop_loss_percent": 5.0},
    {"reference_price": 100.0, "entry_offset_percent": 0.0},
    {"reference_price": 100.0, "breakout_buffer_percent": 0.5},
])
def test_parameters(params: dict) -> None:
    assert any(_compare(_frame(seed=seed), params)[0].any() for seed in range(4))


def test_a_day_that_ends_early_flattens_on_the_next() -> None:
    """No bar after 14:00 New York time, so the 16:00 exit never fires."""
    params = {**PARAMS, "stop_loss_percent": 5.0}
    reasons = [_reasons(_compare(_frame(seed=s, end_hour=14), params)) for s in range(4)]
    assert "day_reset_flatten" in set().union(*reasons)


def test_frames_that_stop_at_any_bar() -> None:
    """The last bar has its own exit rule; cut one busy day at every length."""
    df = _frame("30min", days=5, seed=3)
    for size in range(1, len(df) + 1):
        _compare(df.iloc[:size], {**PARAMS, "stop_loss_percent": 5.0})


def test_an_empty_frame_has_the_same_outcome() -> None:
    df = _frame().iloc[:0]
    pc.assert_same_outcome(
        lambda: OLD.generate_signals(df, PARAMS), lambda: NEW.generate_signals(df, PARAMS)
    )


@pytest.mark.parametrize(
    "kind", ["nan_prices", "string_index", "time_index", "warm_up", "ask", "whole_numbers"]
)
def test_unusual_frames(kind: str) -> None:
    traded = 0
    for seed in range(4):
        df = _frame(seed=seed)
        if kind == "nan_prices":
            df.loc[df.index[40::37], ["high", "low", "close"]] = np.nan
        elif kind == "string_index":
            df.index = [f"bar-{i}" for i in range(len(df))]
        elif kind == "time_index":
            df = df.set_index("timestamp")
        elif kind == "warm_up":
            df.attrs["trading_start"] = "2024-03-08T15:00:00+00:00"
        elif kind == "ask":
            for column in ("open", "high", "low", "close"):
                df[f"ask_{column}"] = df[column] + 0.02
            df.loc[df.index[::3], "ask_high"] = np.nan
        else:
            prices = ["open", "high", "low", "close"]
            df[prices] = (df[prices] * 10).round().astype(int)
        params = {"reference_price": 1000.0} if kind == "whole_numbers" else PARAMS
        traded += int(_compare(df, params)[0].sum())
    assert traded > 0


def test_prices_that_land_exactly_on_a_level() -> None:
    """All prices and level distances are eighths, so equality really happens."""
    params = {
        "reference_price": 100.0,
        "entry_offset_percent": 0.25,
        "stop_loss_percent": 0.5,
        "breakout_buffer_percent": 0.5,
    }
    prices = ["open", "high", "low", "close"]
    armed_on_the_level = filled_on_the_level = 0
    for seed in range(12):
        df = _frame("15min", seed=seed)
        df[prices] = (df[prices] * 8).round() / 8
        _, _, signals, _ = _compare(df, params)
        level = signals["midnight_close"] + 0.5
        armed_on_the_level += int(((df["high"] == level) & ~signals["armed"]).sum())
        filled_on_the_level += int((df["high"] == signals["entry_stop"].shift(1)).sum())
    assert armed_on_the_level > 0
    assert filled_on_the_level > 0
