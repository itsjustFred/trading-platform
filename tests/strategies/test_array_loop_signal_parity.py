"""Old versus new ``generate_signals`` of channel_breakout and post_vix_dip_buy.

Their bar loops read and write arrays instead of one pandas cell at a time.
Every output must equal the frozen implementation, on frames that really trade.
"""

from __future__ import annotations

import importlib

import numpy as np
import pandas as pd
import pytest

from tests.strategies import parity_common as pc

CHANNEL_OLD = pc.load_frozen("old_channel_breakout")
CHANNEL_NEW = importlib.import_module("strategies.channel_breakout.channel_breakout")
VIX_OLD = pc.load_frozen("old_post_vix_dip_buy")
VIX_NEW = importlib.import_module("strategies.post_vix_dip_buy.post_vix_dip_buy")
VOLATILITY_OLD = pc.load_frozen("old_volatility_breakout")
VOLATILITY_NEW = importlib.import_module("strategies.volatility_breakout.volatility_breakout")

FAST = {"ema_period": 20, "min_gap_size": 0.01}

#: Parameters and an exit reason each set must produce.
CHANNEL_CASES = [
    (FAST, "channel_exit"),
    ({**FAST, "use_channel_exit": False, "atr_multiplier": 0.5}, "trailing_stop"),
    ({**FAST, "use_channel_exit": False, "atr_multiplier": 50.0}, "session_close"),
    ({**FAST, "use_fixed_stop_loss": True, "stop_loss_amount": 4.0}, "fixed_stop"),
    (
        {**FAST, "use_channel_exit": False, "use_ema_exit": True, "atr_multiplier": 50.0},
        "ema_exit",
    ),
    ({**FAST, "use_gap_filter": False, "exit_on_session_close": False}, "channel_exit"),
    ({**FAST, "enable_long": False}, "channel_exit"),
    ({**FAST, "enable_short": False, "use_ema_filter": False}, "channel_exit"),
]


def _walk(freq: str, days: int, seed: int, scale: float = 0.003, **kwargs) -> pd.DataFrame:
    stamps = pc.session_timestamps(pc.weekdays("2024-03-04", days), freq=freq)
    rng = np.random.default_rng(seed)
    closes = 100.0 * np.exp(np.cumsum(rng.normal(0, scale, len(stamps))))
    return _gapped(stamps, closes, rng, seed=seed, **kwargs)


def _gapped(stamps, closes, rng, **kwargs) -> pd.DataFrame:
    """OHLCV frame whose days open away from the previous close, up and down."""
    day = pd.factorize(stamps.tz_convert("America/New_York").date)[0]
    if len(day):
        steps = np.exp(np.cumsum(rng.choice([-0.012, 0.012], size=day.max() + 1)))
        closes = closes * steps[day]
    df = pc.make_ohlcv_frame(stamps, closes, spread=0.05, **kwargs)
    first = np.r_[False, day[1:] != day[:-1]]
    df.loc[first, "open"] = df.loc[first, "close"]
    df["high"] = df[["open", "close"]].max(axis=1) + 0.05
    df["low"] = df[["open", "close"]].min(axis=1) - 0.05
    return df


def _mutate(df: pd.DataFrame, kind: str) -> pd.DataFrame:
    if kind == "nan_prices":
        df.loc[df.index[40::37], ["high", "low", "close"]] = np.nan
    elif kind == "nan_open":
        df.loc[df.index[40::37], "open"] = np.nan
    elif kind == "string_index":
        df.index = [f"bar-{i}" for i in range(len(df))]
    elif kind == "no_open":
        df = df.drop(columns=["open"])
    elif kind == "no_volume":
        df = df.drop(columns=["volume"])
    elif kind == "missing_days":
        ny_day = df["timestamp"].dt.tz_convert("America/New_York").dt.day
        df = df[~ny_day.isin([6, 7, 13])].reset_index(drop=True)
    elif kind == "warm_up":
        df.attrs["trading_start"] = "2024-03-08T00:00:00+00:00"
    return df


KINDS = [
    "nan_prices",
    "nan_open",
    "string_index",
    "no_open",
    "no_volume",
    "missing_days",
    "warm_up",
]


@pytest.mark.parametrize(("params", "reason"), CHANNEL_CASES)
def test_channel_breakout_parameters(params: dict, reason: str) -> None:
    reasons: set[str] = set()
    for seed, freq in ((1, "5min"), (2, "15min"), (3, "30min")):
        df = _walk(freq, 14, seed)
        new = CHANNEL_NEW.generate_signals(df, params)
        pc.assert_signal_outputs_equal(CHANNEL_OLD.generate_signals(df, params), new)
        reasons |= set(new[2]["exit_reason"].dropna())
    assert reason in reasons


def test_channel_breakout_trades_both_directions() -> None:
    _, _, indicators, _ = CHANNEL_NEW.generate_signals(_walk("5min", 14, 1), FAST)
    assert set(indicators["direction"].dropna()) == {"LONG", "SHORT"}


def test_channel_breakout_flattens_after_a_day_that_ended_early() -> None:
    """A half day never reaches the session-close bar: the next day's first bar exits."""
    days = pc.weekdays("2024-03-04", 14)
    half_days = dict.fromkeys(days[3::3], "12:00")
    stamps = pc.session_timestamps(days, freq="5min", day_end=half_days)
    rng = np.random.default_rng(4)
    df = _gapped(stamps, 100.0 * np.exp(np.cumsum(rng.normal(0, 0.003, len(stamps)))), rng)
    params = {**FAST, "use_channel_exit": False, "atr_multiplier": 50.0}
    new = CHANNEL_NEW.generate_signals(df, params)
    pc.assert_signal_outputs_equal(CHANNEL_OLD.generate_signals(df, params), new)
    first_bar = df["timestamp"].dt.tz_convert("America/New_York").dt.strftime("%H:%M") == "08:00"
    assert (new[1] & first_bar).any()


@pytest.mark.parametrize("kind", [*KINDS, "no_timestamp"])
def test_channel_breakout_frames(kind: str) -> None:
    df = _mutate(_walk("5min", 12, 5), kind)
    if kind == "no_timestamp":
        df = df.drop(columns=["timestamp"])
    old = CHANNEL_OLD.generate_signals(df, FAST)
    new = CHANNEL_NEW.generate_signals(df, FAST)
    pc.assert_signal_outputs_equal(old, new)
    assert new[0].any()


def _vix_closes(start: str | None = None, end: str | None = None) -> pd.Series:
    """A VIX that spikes above 10% on every third day."""
    days = pd.date_range("2023-06-01", "2024-07-31", freq="D", tz="UTC")
    return pd.Series(np.where(np.arange(len(days)) % 3 == 0, 30.0, 24.0), index=days)


VIX_BASE = {"use_htf_filter": False, "spx_drop_min": 0.0, "use_near_support": False}
VIX_CASES = [
    ({**VIX_BASE, "rsi_oversold": 60.0}, "stop_loss"),
    ({**VIX_BASE, "rsi_oversold": 60.0, "profit_pct": 0.2}, "take_profit"),
    ({**VIX_BASE, "stop_pct": 20.0, "profit_pct": 50.0}, "scale_50pct_power_hour"),
    ({**VIX_BASE, "require_bull_candle": True, "rsi_oversold": 70.0}, "stop_loss"),
    ({**VIX_BASE, "use_near_support": True, "support_buffer": 50.0}, "stop_loss"),
    ({**VIX_BASE, "use_orb_mode": False, "rsi_oversold": 60.0}, "stop_loss"),
]


@pytest.fixture
def vix(monkeypatch):
    for module in (VIX_OLD, VIX_NEW):
        monkeypatch.setattr(module, "_load_vix_data", _vix_closes)


@pytest.mark.parametrize(("params", "reason"), VIX_CASES)
def test_post_vix_parameters(vix, params: dict, reason: str) -> None:
    reasons: set[str] = set()
    for seed, freq in ((1, "5min"), (2, "15min"), (3, "30min")):
        df = _walk(freq, 14, seed)
        new = VIX_NEW.generate_signals(df, params)
        pc.assert_signal_outputs_equal(VIX_OLD.generate_signals(df, params), new)
        reasons |= set(new[2]["exit_reason"].dropna())
    assert reason in reasons


def test_post_vix_flattens_a_trade_left_open_overnight(vix) -> None:
    """Days that end at noon never reach the power-hour bar."""
    days = pc.weekdays("2024-03-04", 14)
    stamps = pc.session_timestamps(days, freq="15min", day_end="12:00")
    rng = np.random.default_rng(4)
    df = _gapped(stamps, 100.0 + np.cumsum(rng.normal(0, 0.1, len(stamps))), rng)
    params = {**VIX_BASE, "stop_pct": 20.0, "profit_pct": 50.0, "rsi_oversold": 60.0}
    new = VIX_NEW.generate_signals(df, params)
    pc.assert_signal_outputs_equal(VIX_OLD.generate_signals(df, params), new)
    assert "eod_flatten" in set(new[2]["exit_reason"].dropna())


@pytest.mark.parametrize("kind", KINDS)
def test_post_vix_frames(vix, kind: str) -> None:
    df = _mutate(_walk("5min", 12, 5), kind)
    params = {**VIX_BASE, "rsi_oversold": 60.0}
    new = VIX_NEW.generate_signals(df, params)
    pc.assert_signal_outputs_equal(VIX_OLD.generate_signals(df, params), new)
    assert new[0].any()


def test_post_vix_trend_filter(vix) -> None:
    """More than 200 days, so the daily SMA200 is known for part of the frame."""
    stamps = pc.session_timestamps(pc.weekdays("2023-06-05", 260), freq="1h")
    rng = np.random.default_rng(8)
    closes = 100.0 * np.exp(np.cumsum(rng.normal(1e-4, 0.002, len(stamps))))
    df = _gapped(stamps, closes, rng)
    params = {**VIX_BASE, "use_htf_filter": True, "rsi_oversold": 70.0}
    new = VIX_NEW.generate_signals(df, params)
    pc.assert_signal_outputs_equal(VIX_OLD.generate_signals(df, params), new)
    assert new[0].any()
    assert new[2]["SMA200"].notna().any()


def test_post_vix_without_vix_data(monkeypatch) -> None:
    for module in (VIX_OLD, VIX_NEW):
        monkeypatch.setattr(module, "_load_vix_data", lambda *a, **k: None)
    df = _walk("15min", 8, 6)
    new = VIX_NEW.generate_signals(df, VIX_BASE)
    pc.assert_signal_outputs_equal(VIX_OLD.generate_signals(df, VIX_BASE), new)
    assert not new[0].any()


@pytest.mark.parametrize("size", [0, 1, 5, 21])
@pytest.mark.parametrize(
    ("old", "new"), [(CHANNEL_OLD, CHANNEL_NEW), (VIX_OLD, VIX_NEW)], ids=["channel", "vix"]
)
def test_short_frames(vix, old, new, size: int) -> None:
    df = _walk("5min", 1, 1).iloc[:size]

    pc.assert_same_outcome(
        lambda: old.generate_signals(df, {}), lambda: new.generate_signals(df, {})
    )


# ─── Prices that land exactly on a level ─────────────────────────────────────


def _tied_walk(seed: int, freq: str = "15min", days: int = 14) -> pd.DataFrame:
    """Whole-number prices in a narrow band: closes meet channels, stops, EMA and VWAP exactly."""
    stamps = pc.session_timestamps(pc.weekdays("2024-03-04", days), freq=freq)
    rng = np.random.default_rng(seed)
    closes = 100.0 + np.cumsum(rng.choice([-1, 0, 0, 1], size=len(stamps)))
    df = pc.make_ohlcv_frame(stamps, closes, spread=0.0, seed=seed)
    day = pd.factorize(stamps.tz_convert("America/New_York").date)[0]
    first = np.r_[False, day[1:] != day[:-1]]
    df.loc[first, "open"] = df.loc[first, "close"]
    df["high"] = df[["open", "close"]].max(axis=1)
    df["low"] = df[["open", "close"]].min(axis=1)
    df["volume"] = 1.0
    return df


@pytest.mark.parametrize(
    "params",
    [
        {"use_gap_filter": False, "use_ema_filter": False},
        {"use_gap_filter": False, "use_ema_filter": False, "use_channel_exit": False,
         "use_ema_exit": True, "ema_period": 1, "atr_multiplier": 50.0},
        {"use_gap_filter": False, "use_ema_filter": False, "use_channel_exit": False,
         "use_fixed_stop_loss": True, "stop_loss_amount": 40.0, "atr_multiplier": 50.0},
    ],
)
def test_channel_breakout_ties(params: dict) -> None:
    traded = 0
    for seed in range(12):
        df = _tied_walk(seed)
        new = CHANNEL_NEW.generate_signals(df, params)
        pc.assert_signal_outputs_equal(CHANNEL_OLD.generate_signals(df, params), new)
        traded += int(new[0].sum())
    assert traded > 20


def test_channel_breakout_refuses_a_close_on_the_ema() -> None:
    """With a period of 1 the EMA is the close itself, so the strict filter lets nothing in."""
    params = {"use_gap_filter": False, "use_ema_filter": True, "ema_period": 1}
    for seed in range(4):
        df = _tied_walk(seed)
        new = CHANNEL_NEW.generate_signals(df, params)
        pc.assert_signal_outputs_equal(CHANNEL_OLD.generate_signals(df, params), new)
        assert not new[0].any()


@pytest.mark.parametrize("orb", [True, False])
def test_post_vix_ties(vix, orb: bool) -> None:
    params = {**VIX_BASE, "rsi_oversold": 90.0, "stop_pct": 1.0, "profit_pct": 2.0,
              "use_orb_mode": orb}
    traded = 0
    for seed in range(16):
        df = _tied_walk(seed)
        new = VIX_NEW.generate_signals(df, params)
        pc.assert_signal_outputs_equal(VIX_OLD.generate_signals(df, params), new)
        traded += int(new[0].sum())
    assert traded > 20


@pytest.mark.parametrize(("force_close", "atr_mult"), [(0, 1.0), (60, 1.0), (60, 0.2)])
def test_volatility_breakout_ties(force_close: int, atr_mult: float) -> None:
    params = {"atr_period": 1, "daily_atr_period": 1, "atr_mult": atr_mult,
              "force_close_in_min": force_close}
    traded = 0
    for seed in range(24):
        df = _tied_walk(seed)
        new = VOLATILITY_NEW.generate_signals(df, params)
        pc.assert_signal_outputs_equal(VOLATILITY_OLD.generate_signals(df, params), new)
        traded += int(new[0].sum())
    assert traded > 20


@pytest.mark.parametrize("strategy", ["channel", "vix", "volatility"])
def test_the_first_bar_after_the_warm_up_may_enter(vix, strategy: str) -> None:
    old, new, params = {
        "channel": (CHANNEL_OLD, CHANNEL_NEW, {"use_gap_filter": False, "use_ema_filter": False}),
        "vix": (VIX_OLD, VIX_NEW, {**VIX_BASE, "rsi_oversold": 90.0}),
        "volatility": (VOLATILITY_OLD, VOLATILITY_NEW, {"daily_atr_period": 1, "atr_mult": 0.2}),
    }[strategy]
    df = _tied_walk(3)
    entries = old.generate_signals(df, params)[0]
    first = int(np.flatnonzero(entries)[-1])
    df.attrs["trading_start"] = df["timestamp"].iloc[first].tz_convert("UTC").isoformat()
    result = new.generate_signals(df, params)
    pc.assert_signal_outputs_equal(old.generate_signals(df, params), result)
    assert int(np.flatnonzero(result[0])[0]) == first
