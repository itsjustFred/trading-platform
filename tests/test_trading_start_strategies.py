"""#849: strategies with their own position state wait for the trading start.

The engine drops entries on warm-up bars. A strategy that still opens its own
simulated position there believes it is in a trade and skips real entries of
the trading window.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from runner.approval_gate import load_strategy_module
from shared.strategy_registry import DEFAULT_STRATEGIES_DIR
from shared.trading_start import TRADING_START_ATTR, first_entry_bar


@dataclass(frozen=True)
class Case:
    freq: str
    bars: int
    volatility: float
    seed: int = 1
    params: dict[str, Any] = field(default_factory=dict)


#: Every native strategy whose own position, "traded today" flag or entry
#: spacing can block a later entry, with a random walk on which it trades. Not listed:
#: ``trend_following`` and ``pine_supertrend_dema`` hold a position too, but a new
#: entry signal needs a counter signal first, and that ends the old position.
CASES = {
    "channel_breakout": Case(
        "30min", 900, 0.003, params={"use_gap_filter": False, "ema_period": 20}
    ),
    "cross_asset_momentum": Case("1D", 700, 0.012),
    "custom_swings_supertrend": Case("1h", 700, 0.004),
    "donchian_breakout_atr": Case("1h", 700, 0.004),
    "gold_momentum": Case("1D", 700, 0.012),
    "intraday_volatility_breakout": Case(
        "15min",
        900,
        0.002,
        params={
            "entry_time": "08:00",
            "max_entry_time": "20:00",
            "regime_filter_mode": "low",
            "atr_regime_factor": 5.0,
        },
    ),
    "mean_reversion_rsi_bb": Case("1D", 400, 0.012, params={"sigma": 0.02}),
    "pine_superosc_vumanchu": Case("1h", 700, 0.004, seed=3),
    "post_vix_dip_buy": Case(
        "30min",
        900,
        0.003,
        params={
            "spx_drop_min": 0.0,
            "use_htf_filter": False,
            "use_near_support": False,
            "rsi_oversold": 60.0,
        },
    ),
    "qg_30min_es_breakout_strategy": Case("30min", 900, 0.003),
    "ref_bracket_long": Case("1h", 700, 0.004),
    "ref_bracket_short": Case("1h", 700, 0.004),
    "risk_parity": Case("1D", 700, 0.012, seed=2),
    "sector_rotation": Case("1D", 700, 0.012, seed=2),
    "short_term_reversal": Case("1D", 700, 0.025),
    "stat_arb_pairs": Case("1D", 700, 0.012),
    "us100_scalper": Case(
        "15min",
        900,
        0.002,
        params={
            "reference_price": 100.0,
            "entry_offset_percent": 0.02,
            "breakout_buffer_percent": 0.02,
        },
    ),
    "volatility_breakout": Case("30min", 900, 0.003),
}


def _frame(case: Case) -> pd.DataFrame:
    rng = np.random.default_rng(case.seed)
    n, vol = case.bars, case.volatility
    close = 100 * np.exp(np.cumsum(rng.normal(0, vol, n)))
    open_ = np.r_[100, close[:-1]] * (1 + rng.normal(0, vol / 3, n))
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq=case.freq, tz="UTC"),
            "open": open_,
            "high": np.maximum(open_, close) * (1 + abs(rng.normal(0, vol / 2, n))),
            "low": np.minimum(open_, close) * (1 - abs(rng.normal(0, vol / 2, n))),
            "close": close,
            "volume": 1000.0,
        }
    )


def _spiking_vix(start: str | None = None, end: str | None = None) -> pd.Series:
    """A VIX that spikes every fourth day, so ``post_vix_dip_buy`` stays active."""
    days = pd.date_range("2023-12-01", periods=120, freq="D")
    return pd.Series([30.0 if i % 4 == 0 else 20.0 for i in range(len(days))], index=days)


_BREAKOUT = CASES["intraday_volatility_breakout"]


@pytest.mark.parametrize(
    ("name", "case"),
    [
        *(pytest.param(name, case, id=name) for name, case in sorted(CASES.items())),
        # Without candle-close confirmation the signal bar is the candidate itself.
        pytest.param(
            "intraday_volatility_breakout",
            replace(_BREAKOUT, params=_BREAKOUT.params | {"use_candle_close": False}),
            id="intraday_volatility_breakout-touch",
        ),
    ],
)
def test_a_warmup_entry_never_hides_a_window_entry(name, case, monkeypatch):
    module = load_strategy_module(DEFAULT_STRATEGIES_DIR / name / f"{name}.py")
    if hasattr(module, "_load_vix_data"):
        monkeypatch.setattr(module, "_load_vix_data", _spiking_vix)
    frame = _frame(case)

    def entry_bars(start: pd.Timestamp | None = None) -> np.ndarray:
        df = frame.copy()
        if start is not None:
            df.attrs[TRADING_START_ATTR] = start.isoformat()
        return np.flatnonzero(module.generate_signals(df, dict(case.params))[0])

    unrestricted = entry_bars()
    # The boundary is inclusive: a window that starts on a signal bar keeps it.
    first = unrestricted[0]
    assert entry_bars(frame["timestamp"].iloc[first])[0] == first

    recovered = 0
    # Start the window right behind an entry, while its position is still open.
    for warmup_entry in unrestricted[:12]:
        start_bar = warmup_entry + 1
        restricted = entry_bars(frame["timestamp"].iloc[start_bar])
        assert (restricted >= start_bar).all(), "entered on a warm-up bar"
        recovered += len(np.setdiff1d(restricted, unrestricted))

    assert recovered, "no entry was hidden by a warm-up position; the case proves nothing"


def _bars(n: int = 4) -> pd.DataFrame:
    return pd.DataFrame(
        {"timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC")}
    )


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (None, 0),
        ("2023-12-31T00:00:00+00:00", 0),
        ("2024-01-01T02:00:00+00:00", 2),
        ("2024-01-01T02:30:00+00:00", 3),  # between two bars: the next one
        ("2024-01-02T00:00:00+00:00", 4),  # behind the frame: no bar may enter
    ],
)
def test_first_entry_bar(start, expected):
    frame = _bars()
    if start is not None:
        frame.attrs[TRADING_START_ATTR] = start

    assert first_entry_bar(frame) == expected
    assert first_entry_bar(frame.set_index("timestamp")) == expected
