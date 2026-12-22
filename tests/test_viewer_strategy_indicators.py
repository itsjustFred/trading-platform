"""Replay indicators come from the strategy's own indicator calls, with the run's parameters.

Before this, the viewer regex-matched ``ema``/``atr`` words in the strategy source and
drew SMA(20)/EMA(12)/ATR(14) with fixed default periods, ignoring both what the
strategy computed (a Donchian channel, a DEMA) and the periods the backtest ran with.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from viewer import core, strategy_indicators
from viewer.routers import backtests as backtests_router

DONCHIAN_LIKE = '''
from shared.indicators import core, presets

def _param_int(p, key, default):
    return int(p.get(key, default))

def generate_signals(df, params):
    breakout = _param_int(params, "breakout", 20)
    ema_period = _param_int(params, "ema_period", 200)
    atr_period = _param_int(params, "atr_period", 14)
    high, low, close = df["high"], df["low"], df["close"]
    tr = core.true_range(high, low, close, first_bar="hl")
    atr = presets.atr_mt5_iatr(tr, atr_period)
    hi, lo = presets.donchian_channel(high, low, breakout)
    ema = presets.ema_first_seed(close, ema_period) if ema_period > 0 else None
'''

SUPERTREND_DEMA_LIKE = '''
from shared.indicators import presets

def generate_signals(df, params):
    atr_period = params.get("atr_period", 10)
    atr_mult = params.get("atr_mult", 3.0)
    dema_length = params.get("dema_length", 9)
    st = presets.supertrend_pine_dema(df["high"], df["low"], df["close"], atr_period, atr_mult)
    dema = presets.dema_pine_ta(df["close"], dema_length)
'''

EWM_LIKE = '''
def generate_signals(df, params):
    fast_length = params.get('fast_length', 9)
    slow_length = params.get('slow_length', 21)
    close = df['close']
    fast = close.ewm(span=fast_length, adjust=False).mean()
    slow = close.ewm(span=slow_length, adjust=False).mean()
'''


def _labels(source: str, params: dict) -> list[str]:
    specs = strategy_indicators.detect_strategy_indicators(source, params)
    return [strategy_indicators.spec_label(spec) for spec in specs]


def test_donchian_strategy_resolves_channel_ema_and_atr_from_run_params():
    labels = _labels(DONCHIAN_LIKE, {"breakout": 55, "ema_period": 100, "atr_period": 10})

    assert labels == ["ATR(10)", "Donchian(55)", "EMA(100)"]


def test_source_defaults_apply_when_the_run_did_not_set_a_parameter():
    labels = _labels(DONCHIAN_LIKE, {})

    assert labels == ["ATR(14)", "Donchian(20)", "EMA(200)"]


def test_disabled_indicator_period_is_not_drawn():
    # ema_period=0 switches the EMA filter off in the strategy.
    labels = _labels(DONCHIAN_LIKE, {"ema_period": 0})

    assert "EMA(0)" not in labels
    assert not any(label.startswith("EMA") for label in labels)


def test_supertrend_and_dema_use_the_strategy_parameters_not_the_chart_defaults():
    labels = _labels(SUPERTREND_DEMA_LIKE, {"atr_period": 12, "atr_mult": 2.5, "dema_length": 21})

    assert labels == ["SuperTrend(12, 2.5)", "DEMA(21)"]


def test_ewm_span_idiom_resolves_through_parameters():
    labels = _labels(EWM_LIKE, {"fast_length": 5, "slow_length": 34})

    assert labels == ["EMA(5)", "EMA(34)"]


def test_unparseable_source_yields_no_specs():
    assert strategy_indicators.detect_strategy_indicators("def broken(:", {}) == []


def _ohlcv(rows: int = 80) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    close = 100 + np.cumsum(rng.normal(0, 1, rows))
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=rows, freq="D"),
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": np.full(rows, 10.0),
        }
    )


def test_compute_builds_the_real_series_and_flags_them_auto_detected():
    df = _ohlcv()
    times = [ts.timestamp() for ts in df["timestamp"]]
    specs = strategy_indicators.detect_strategy_indicators(DONCHIAN_LIKE, {"breakout": 10, "ema_period": 5, "atr_period": 4})

    payloads = core._compute_indicators(df, specs, times)
    by_name = {payload["name"]: payload for payload in payloads}

    assert set(by_name) == {"ATR(4)", "Donchian Upper (10)", "Donchian Lower (10)", "EMA(5)"}
    assert by_name["ATR(4)"]["pane"] == "panel"
    assert by_name["Donchian Upper (10)"]["pane"] == "overlay"
    assert all(payload["auto_detected"] is True for payload in payloads)
    # The upper band is the highest high of the 10 bars BEFORE each bar.
    upper = {point["time"]: point["value"] for point in by_name["Donchian Upper (10)"]["data"]}
    expected = df["high"].shift(1).rolling(10).max().iloc[10]
    assert upper[times[10]] == pytest.approx(expected, abs=1e-5)
    assert times[9] not in upper  # warm-up never draws a line


def test_two_emas_get_different_colours_but_a_channel_keeps_one():
    df = _ohlcv()
    times = [ts.timestamp() for ts in df["timestamp"]]
    specs = strategy_indicators.detect_strategy_indicators(DONCHIAN_LIKE, {"breakout": 10, "ema_period": 5, "atr_period": 4})
    ema = next(spec for spec in specs if spec["builder"] == "ema")
    second = {**ema, "args": {**ema["args"], "period": 8}}

    payloads = core._compute_indicators(df, [*specs, second], times)
    colors = {payload["name"]: payload["color"] for payload in payloads}

    assert colors["EMA(5)"] != colors["EMA(8)"]
    assert colors["Donchian Upper (10)"] == colors["Donchian Lower (10)"]


def test_replay_detection_passes_the_run_parameters(monkeypatch):
    seen: dict = {}

    def fake_detect(identifier, params=None):
        seen["identifier"] = identifier
        seen["params"] = params
        return []

    monkeypatch.setattr(core, "_detect_indicators", fake_detect)

    class _Meta:
        strategies = ["donchian_breakout_atr"]
        parameters = {"breakout": 55}

    class _Result:
        meta = _Meta()

    backtests_router._detect_indicators_for_result(_Result())  # type: ignore[arg-type]

    assert seen == {"identifier": "donchian_breakout_atr", "params": {"breakout": 55}}


def test_real_donchian_strategy_file_is_read_with_its_run_params():
    specs = core._detect_indicators("donchian_breakout_atr", {"breakout": 30, "ema_period": 50, "atr_period": 7})

    assert [strategy_indicators.spec_label(spec) for spec in specs] == ["ATR(7)", "Donchian(30)", "EMA(50)"]


def test_real_supertrend_dema_strategy_file_shows_dema_not_ema():
    specs = core._detect_indicators("pine_supertrend_dema", {})

    labels = [strategy_indicators.spec_label(spec) for spec in specs]
    assert "DEMA(9)" in labels
    assert "SuperTrend(10, 3)" in labels
    assert not any(label.startswith("EMA") for label in labels)


def test_preset_periods_passed_as_keywords_are_resolved():
    source = '''
from shared.indicators import presets

def generate_signals(df, params):
    hi, lo = presets.donchian_channel(df["high"], df["low"], period=params.get("breakout", 20))
'''
    assert _labels(source, {"breakout": 55}) == ["Donchian(55)"]


def test_float_of_a_negative_parameter_keeps_its_sign():
    tree = strategy_indicators.ast.parse('x = float(params.get("offset", 2))')
    call = tree.body[0].value
    resolver = strategy_indicators._Resolver(tree, {"offset": -3})
    assert resolver.resolve(call) == -3.0
    abs_call = strategy_indicators.ast.parse('abs(params.get("offset", 2))').body[0].value
    assert resolver.resolve(abs_call) == 3.0


def test_ewm_and_rolling_idioms_are_drawn_with_the_shared_indicators():
    close = pd.Series(np.linspace(1.0, 2.0, 30), name="close")
    df = pd.DataFrame({"open": close, "high": close, "low": close, "close": close})
    ewm_rows = strategy_indicators.compute_strategy_indicator(
        df, {"kind": strategy_indicators.STRATEGY_KIND, "builder": "ewm", "preset": "ewm", "args": {"period": 9}}
    )
    sma_rows = strategy_indicators.compute_strategy_indicator(
        df, {"kind": strategy_indicators.STRATEGY_KIND, "builder": "sma", "preset": "rolling_mean", "args": {"period": 5}}
    )
    from shared.indicators import core as shared_core

    pd.testing.assert_series_equal(
        ewm_rows[0][1], shared_core.ema(close, 9, seed="first", min_periods=1), check_names=False
    )
    pd.testing.assert_series_equal(sma_rows[0][1], shared_core.sma(close, 5), check_names=False)


@pytest.mark.parametrize("preset_name", sorted(strategy_indicators._PRESET_BUILDERS))
def test_every_mapped_preset_computes_a_series_on_sample_ohlcv(preset_name):
    builder, arg_positions = strategy_indicators._PRESET_BUILDERS[preset_name]
    args = {"period": 5}
    if "multiplier" in arg_positions:
        args["multiplier"] = 3.0
    spec = {
        "kind": strategy_indicators.STRATEGY_KIND,
        "preset": preset_name,
        "builder": builder,
        "args": args,
    }

    rows = strategy_indicators.compute_strategy_indicator(_ohlcv(), spec)

    assert rows, preset_name
    for row in rows:
        assert row.series.notna().any(), preset_name


def test_an_auto_detected_indicator_that_breaks_is_skipped_not_a_500(monkeypatch):
    df = _ohlcv()
    times = [ts.timestamp() for ts in df["timestamp"]]
    params = {"breakout": 10, "ema_period": 5, "atr_period": 4}
    specs = strategy_indicators.detect_strategy_indicators(DONCHIAN_LIKE, params)
    real = strategy_indicators.compute_strategy_indicator

    def breaks_on_ema(frame, spec):
        if spec["builder"] == "ema":
            raise TypeError("preset signature changed")
        return real(frame, spec)

    monkeypatch.setattr(strategy_indicators, "compute_strategy_indicator", breaks_on_ema)

    names = {payload["name"] for payload in core._compute_indicators(df, specs, times)}

    assert names == {"ATR(4)", "Donchian Upper (10)", "Donchian Lower (10)"}


CUSTOM_SWINGS_LIKE = '''
from shared.indicators import presets

def generate_signals(df, st_period=12, st_multiplier=3.0):
    st = presets.supertrend_custom_swings(
        df["high"], df["low"], df["close"], st_period, st_multiplier
    )
'''


def test_supertrend_points_carry_the_trend_direction():
    """The chart colours the line by direction and breaks it at a flip."""
    df = _ohlcv(200)
    times = [ts.timestamp() for ts in df["timestamp"]]
    specs = strategy_indicators.detect_strategy_indicators(SUPERTREND_DEMA_LIKE, {})

    payloads = {p["name"]: p for p in core._compute_indicators(df, specs, times)}

    from shared.indicators import presets

    result = presets.supertrend_pine_dema(df["high"], df["low"], df["close"], 10, 3.0)
    expected = {
        time: int(trend)
        for time, trend, ready in zip(times, result.trend, result.ready, strict=True)
        if ready
    }
    points = payloads["SuperTrend(10, 3)"]["data"]
    assert {point["time"]: point["direction"] for point in points} == expected
    assert set(expected.values()) == {1, -1}
    # Only a line with a direction carries one.
    assert all("direction" not in point for point in payloads["DEMA(9)"]["data"])


def test_custom_swings_supertrend_uses_the_run_parameters():
    """It fell back to the chart's fixed (7, 3) Supertrend, a line the strategy never computed."""
    params = {"st_period": 9, "st_multiplier": 2.0}

    assert _labels(CUSTOM_SWINGS_LIKE, params) == ["SuperTrend(9, 2)"]
    assert _labels(CUSTOM_SWINGS_LIKE, {}) == ["SuperTrend(12, 3)"]
