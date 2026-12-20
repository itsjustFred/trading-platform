"""Synthetic-frame tests for ``strategies/donchian_breakout_atr``.

No market data: small hand-built OHLC frames pin the EA semantics that
parity windows may not reach — channel excludes the signal bar, one
position at a time via simulated SL/TP, EMA filter, session/spread gates
and the broker minimum-stop clamp.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

STRATEGY_PATH = (
    Path(__file__).resolve().parents[2]
    / "strategies"
    / "donchian_breakout_atr"
    / "donchian_breakout_atr.py"
)


def _load():
    spec = importlib.util.spec_from_file_location(
        "donchian_breakout_atr", STRATEGY_PATH
    )
    module = importlib.util.module_from_spec(spec)
    # dataclass introspection resolves cls.__module__ through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _load()
generate_signals = mod.generate_signals

BASE_PARAMS = {
    "breakout": 3,
    "ema_period": 0,
    "atr_period": 3,
    "sl_atr": 1.0,
    "rr": 2.0,
    "point": 0.01,
}


def _frame(rows, *, start="2024-01-01", two_sided_spread=None):
    """rows: (open, high, low, close). Optional constant ask-bid spread."""
    n = len(rows)
    o = np.array([r[0] for r in rows], dtype=float)
    h = np.array([r[1] for r in rows], dtype=float)
    lo = np.array([r[2] for r in rows], dtype=float)
    c = np.array([r[3] for r in rows], dtype=float)
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range(start, periods=n, freq="h", tz="UTC"),
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": 1.0,
        }
    )
    if two_sided_spread is not None:
        s = float(two_sided_spread)
        for col in ("open", "high", "low", "close"):
            df[f"ask_{col}"] = df[col] + s
            df[f"bid_{col}"] = df[col]
    return df


def _flat(count, price=5.0):
    """Bars with true range exactly 1.0 and no gaps (TR stays 1.0)."""
    return [(price, price + 0.5, price - 0.5, price) for _ in range(count)]


def test_long_breakout_entry_levels_and_values():
    rows = [*_flat(6), (10.0, 10.5, 9.5, 10.0), *_flat(3, 10.0)]
    df = _frame(rows)
    entries, exits, indicators, _ = generate_signals(df, dict(BASE_PARAMS))

    assert list(entries).count(True) == 1
    assert entries.iloc[6]
    assert indicators["direction"].iloc[6] == "LONG"
    # atr[6] = mean(TR[4], TR[5], TR[6]) = (1 + 1 + 5.5) / 3 = 2.5
    assert indicators["stop_distance"].iloc[6] == pytest.approx(2.5)
    # sl = min(ask - slD, bid - minD) = min(10 - 2.5, 10 - 0.01) = 7.5
    assert indicators["stop_loss"].iloc[6] == pytest.approx(7.5)
    # tp = ask + slD * rr = 10 + 2.5 * 2 = 15 (one-sided: ask == bid == open)
    assert indicators["take_profit"].iloc[6] == pytest.approx(15.0)
    assert not exits.any()


def test_channel_excludes_the_signal_bar_itself():
    rows = _flat(6)
    # Signal bar: huge high AND close above the prior channel. If the channel
    # wrongly included the signal bar, hi would be 20.5 and no signal fires.
    rows.append((10.0, 20.5, 9.5, 20.0))
    rows += _flat(3, 20.0)
    df = _frame(rows)
    entries, _, indicators, _ = generate_signals(df, dict(BASE_PARAMS))
    assert entries.iloc[6]
    assert indicators["direction"].iloc[6] == "LONG"


def test_short_breakout_mirrored():
    rows = [*_flat(6), (1.0, 1.5, 0.5, 1.0), *_flat(3, 1.0)]
    df = _frame(rows)
    entries, _, indicators, _ = generate_signals(df, dict(BASE_PARAMS))
    assert entries.iloc[6]
    assert indicators["direction"].iloc[6] == "SHORT"
    # atr6 = (1 + 1 + 4.5)/3 = 2.1666...; tp = 1 - 2.1667*2 = -3.3333,
    # NormalizeDouble to 2 digits (point=0.01) -> -3.33
    assert indicators["stop_distance"].iloc[6] == pytest.approx(13.0 / 6.0)
    assert indicators["take_profit"].iloc[6] == pytest.approx(-3.33)


def test_one_position_at_a_time_until_tp_hit():
    rows = _flat(6)
    rows.append((10.0, 10.5, 9.5, 10.0))  # bar 6: long signal
    rows.append((10.0, 10.3, 9.8, 10.2))  # bar 7: fill, no hit
    rows.append((10.2, 15.5, 10.0, 10.5))  # bar 8: TP (15.0) hit -> flat
    rows += [(11.0, 11.5, 10.5, 11.0)] * 2  # bars 9-10: inside channel
    rows.append((16.0, 16.5, 15.5, 16.0))  # bar 11: new breakout -> entry
    rows += _flat(2, 16.0)
    df = _frame(rows)
    entries, _, _indicators, _ = generate_signals(df, dict(BASE_PARAMS))

    assert list(entries).count(True) == 2
    assert entries.iloc[6]
    assert entries.iloc[11]
    # No entries while the first position is open (bars 7-10).
    assert not entries.iloc[7:11].any()


def test_no_reentry_while_position_open():
    rows = _flat(6)
    rows.append((10.0, 10.5, 9.5, 10.0))  # signal
    rows.append((10.0, 10.3, 9.8, 10.2))  # fill bar 7
    # bar 8: another close above the channel but position still open.
    rows.append((10.4, 11.0, 10.1, 10.9))
    rows += _flat(4, 10.9)
    df = _frame(rows)
    entries, _, _, _ = generate_signals(df, dict(BASE_PARAMS))
    assert list(entries).count(True) == 1


def test_ema_filter_blocks_long():
    # 150 bars at 30 then a gentle drift to 20: EMA(200) still sits well
    # above 21, so the bar-220 close of 21 breaks the 3-bar channel yet
    # stays below the EMA -> the EA's longOk gate blocks the long.  The
    # drift is slower than the low offset, so no downside breakout fires
    # on the way down either.
    rows = [(30.0, 30.3, 29.7, 30.0)] * 150
    # 60 bars drifting 30 -> 20 (~-0.167/bar), wide enough ranges that
    # neither channel side breaks during the drift.
    for k in range(60):
        c = 30.0 - (k + 1) * (10.0 / 60.0)
        rows.append((c, c + 0.3, c - 0.3, c))
    rows += [(20.0, 20.3, 19.7, 20.0)] * 10  # bars 210-219: flat channel
    rows.append((21.0, 21.3, 20.8, 21.0))    # bar 220: breakout close
    rows += _flat(2, 21.0)
    df = _frame(rows)

    blocked, _, ind_b, _ = generate_signals(df, dict(BASE_PARAMS, ema_period=200))
    assert not (blocked & (ind_b["direction"] == "LONG")).any()
    assert "ema" in ind_b

    unblocked, _, ind_u, _ = generate_signals(df, dict(BASE_PARAMS))
    assert unblocked.iloc[220]
    assert ind_u["direction"].iloc[220] == "LONG"


def test_session_window_uses_entry_bar_hour():
    rows = [*_flat(11), (10.0, 10.5, 9.5, 10.0), *_flat(4, 10.0)]
    df = _frame(rows, start="2024-01-01")  # hourly from 00:00 UTC
    # Signal bar 11 -> entry bar 12 opens at hour 12.
    entries, _, _, _ = generate_signals(
        df, dict(BASE_PARAMS, start_hour=12, end_hour=13)
    )
    assert entries.iloc[11]

    entries2, _, _, _ = generate_signals(
        df, dict(BASE_PARAMS, start_hour=13, end_hour=14)
    )
    assert not entries2.any()


def test_max_spread_filter():
    rows = [*_flat(6), (10.0, 10.5, 9.5, 10.0), *_flat(3, 10.0)]
    # spread 0.05 = 5 points at point=0.01
    df = _frame(rows, two_sided_spread=0.05)
    entries, _, _, _ = generate_signals(
        df, dict(BASE_PARAMS, max_spread=3)
    )
    assert not entries.any()
    entries2, _, _, _ = generate_signals(
        df, dict(BASE_PARAMS, max_spread=10)
    )
    assert entries2.iloc[6]


def test_nan_spread_rejects_entry_when_filter_on():
    rows = [*_flat(6), (10.0, 10.5, 9.5, 10.0), *_flat(3, 10.0)]
    df = _frame(rows, two_sided_spread=0.02)
    # Corrupt the entry bar's (index 7) ask open -> NaN spread.
    df.loc[df.index[7], "ask_open"] = np.nan
    entries, _, _, _ = generate_signals(df, dict(BASE_PARAMS, max_spread=10))
    # NaN > max_spread is False in IEEE — the filter must reject, not bypass.
    assert not entries.iloc[6]
    # With the filter off the same frame still enters.
    entries2, _, _, _ = generate_signals(df, dict(BASE_PARAMS))
    assert entries2.iloc[6]


def test_stops_level_clamp_widens_stop_but_not_sizing_distance():
    rows = [*_flat(6), (10.0, 10.5, 9.5, 10.0), *_flat(3, 10.0)]
    # Two-sided spread 0.02, point 0.01 -> minD = 0.01, spread + minD = 0.03.
    df = _frame(rows, two_sided_spread=0.02)
    entries, _, indicators, _ = generate_signals(
        df, dict(BASE_PARAMS, sl_atr=0.00001)
    )
    assert entries.iloc[6]
    # The armed SL clamps to the broker minimum: sl = min(ask - slD,
    # bid - minD) = min(~10.02, 10.00 - 0.01) = 9.99.
    assert indicators["stop_loss"].iloc[6] == pytest.approx(9.99)
    # But sizing distance stays the RAW slD = 0.00001 * atr(2.5) = 2.5e-5:
    # the EA's LotsForRisk runs before the broker clamp.
    assert indicators["stop_distance"].iloc[6] == pytest.approx(2.5e-5)


def test_two_sided_tp_uses_ask_side_for_long():
    rows = [*_flat(6), (10.0, 10.5, 9.5, 10.0), *_flat(3, 10.0)]
    df = _frame(rows, two_sided_spread=0.02)
    entries, _, indicators, _ = generate_signals(df, dict(BASE_PARAMS))
    assert entries.iloc[6]
    # ask_ref = ask_open[7] = 10.02, slD = 2.5, rr = 2 -> tp = 10.02 + 5.0
    assert indicators["take_profit"].iloc[6] == pytest.approx(15.02)
    # sl = min(10.02 - 2.5, 10.00 - 0.01) = 7.52
    assert indicators["stop_loss"].iloc[6] == pytest.approx(7.52)


def test_no_entry_on_last_bar():
    rows = [*_flat(6), (10.0, 10.5, 9.5, 10.0)]
    df = _frame(rows)
    entries, _, _, _ = generate_signals(df, dict(BASE_PARAMS))
    # Breakout on the final bar cannot fill (no next bar) -> suppressed.
    assert not entries.iloc[-1]


def test_position_survives_weekend_gap():
    """A position opened Friday stays armed over the weekend: the EA holds
    it (HasPosition) and Monday breakouts are blocked until SL/TP hits."""
    rows = _flat(6)
    rows.append((10.0, 10.5, 9.5, 10.0))   # bar 6 Fri: long signal
    rows.append((10.0, 10.3, 9.8, 10.2))   # bar 7 Fri: fill, TP ~15
    rows.append((10.2, 10.5, 9.9, 10.2))   # Mon bar 8: no hit
    rows.append((10.3, 11.5, 10.1, 11.0))  # Mon bar 9: breakout close but
    # position still open -> blocked (the phantom-reentry case).
    rows.append((10.4, 10.6, 10.0, 10.4))  # Mon bar 10: flat
    rows.append((10.5, 15.5, 10.2, 10.8))  # Mon bar 11: TP (15.0) hit
    rows.append((16.0, 16.5, 15.5, 16.0))  # Mon bar 12: breakout -> entry
    rows += _flat(2, 16.0)
    df = _frame(rows)
    # Wed-Thu bars, then Friday evening, then the Monday reopen — a ~51h
    # gap with no bars, like a real FX weekend.
    df["timestamp"] = pd.to_datetime(
        [
            "2024-01-03 18:00",
            "2024-01-03 19:00",
            "2024-01-03 20:00",
            "2024-01-03 21:00",
            "2024-01-03 22:00",
            "2024-01-03 23:00",
            "2024-01-05 20:00",
            "2024-01-05 21:00",
            "2024-01-08 00:00",
            "2024-01-08 01:00",
            "2024-01-08 02:00",
            "2024-01-08 03:00",
            "2024-01-08 04:00",
            "2024-01-08 05:00",
            "2024-01-08 06:00",
        ],
        utc=True,
    )
    entries, _, _, _ = generate_signals(df, dict(BASE_PARAMS))
    assert entries.iloc[6]
    # The Monday breakout at bar 9 must NOT fire while the Friday position
    # is still open; the post-TP breakout at bar 12 does.
    assert not entries.iloc[9]
    assert entries.iloc[12]
    assert list(entries).count(True) == 2


def test_ema_gate_waits_for_full_period_history():
    """MT5 ``iMA(period)`` has no value until ``period`` bars of history
    exist — the EA's ``CopyBuffer`` fails and it returns early. The
    first-seeded preset emits values from bar 0, so the gate must stay
    shut for signal bars ``i < ema_period - 1`` and open exactly at
    ``i == ema_period - 1``."""
    rows = _flat(8)
    rows.append((6.0, 6.5, 5.8, 6.2))   # bar 8: breakout, i < 9 -> blocked
    rows.append((6.3, 7.0, 6.0, 6.6))   # bar 9: breakout, first eligible
    rows += _flat(2, 6.6)
    df = _frame(rows)
    entries, _, _, _ = generate_signals(df, dict(BASE_PARAMS, ema_period=10))
    assert not entries.iloc[8]
    assert entries.iloc[9]
    assert list(entries).count(True) == 1


def test_atr_warmup_allows_first_valid_atr_bar():
    """``iATR``'s first value lands at index ``atr_period - 1``; with
    ``atr_period > breakout`` the loop must not skip that bar (the EA's
    ``CopyBuffer`` succeeds there)."""
    rows = _flat(4)
    rows.append((6.0, 6.5, 5.8, 6.2))   # bar 4: breakout, ATR first valid
    rows += _flat(2, 6.2)
    df = _frame(rows)
    entries, _, _, _ = generate_signals(
        df, dict(BASE_PARAMS, breakout=2, atr_period=5, ema_period=0)
    )
    assert entries.iloc[4]
    assert list(entries).count(True) == 1


def test_parity_yaml_disables_engine_warmup():
    """Regression pin: ``warmup_days`` must stay 0. The engine feeds
    warm-up bars to ``generate_signals``, so the one-position state
    machine would advance over them and could arm a phantom position at
    ``range.from`` that blocks the first trading-window entries (the
    first XAUUSD divergence in the PR #745 parity runs)."""
    import yaml

    cfg = yaml.safe_load(
        (STRATEGY_PATH.parent / "mt5" / "parity.yaml").read_text()
    )
    assert cfg["warmup_days"] == 0


def test_sl_hit_frees_slot_for_later_breakout():
    rows = _flat(6)
    rows.append((10.0, 10.5, 9.5, 10.0))  # bar 6: signal, slD=2.5 -> SL ~7.5
    rows.append((10.0, 10.3, 9.8, 10.2))  # bar 7: fill at 10, no hit
    rows.append((10.0, 10.4, 7.0, 9.0))   # bar 8: SL hit (low 7.0 <= 7.5)
    rows += [(9.5, 9.8, 9.2, 9.5)] * 3    # bars 9-11: drift down
    rows.append((12.0, 12.5, 11.5, 12.0))  # bar 12: breakout above channel
    rows += _flat(2, 12.0)
    df = _frame(rows)
    entries, _, _, _ = generate_signals(df, dict(BASE_PARAMS))
    assert entries.iloc[6]
    # Channel at bar 12 covers bars 9-11 (hi 9.8) -> 12 > 9.8 fires.
    assert entries.iloc[12]
    assert list(entries).count(True) == 2
