"""
Tests fuer Strategie: Price Channel Bidirectional (MT5-EA-Port).

Deterministische Synthetic-Frame-Tests (keine Marktdaten noetig),
channel_period=10, Trend-Filter aus, damit nur die Kanal-Mechanik prueft:
- Entry = Limit-Order auf der Kanalgrenze (lower+spread / upper-spread),
  expiry_bars=1, nur waehrend flat
- Level-Exit = gegenueberliegende Kanalgrenze, nur auf dem ersten Bar,
  dessen Range die Ebene erreicht
- Richtungsauswahl: naechster beruehrter Bound gewinnt, Gleichstand ->
  naeher am Open, letztes/live -> naeher am Close
- EMA/SMA-Filter unterdruecken Entries; trade_direction sperrt eine Seite
- Sizing-Spalten (stop_distance, sizing_sl_price) nur auf Entry-Bars
"""

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
STRATEGY_PATH = (
    PROJECT_ROOT / "strategies" / "price_channel_bidirectional" / "price_channel_bidirectional.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "price_channel_bidirectional", str(STRATEGY_PATH)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _frame() -> pd.DataFrame:
    """25 1h-Bars. Breite Bars (H=103/L=97) an 4,9,14,19,24 halten den
    10er-Kanal stabil auf [97,103]; Quiet-Barres H=101/L=99 liegen strikt
    darin. Dip-Barres 12/13 (L=90/89) loesen den Long aus, Bar 16 (H=104)
    den Channel-Upper-Exit."""
    n = 25
    stamps = pd.date_range("2024-01-02 00:00", periods=n, freq="h", tz="UTC")
    opens = np.full(n, 100.0)
    highs = np.full(n, 101.0)
    lows = np.full(n, 99.0)
    closes = np.full(n, 100.0)
    for i in (4, 9, 14, 19, 24):
        highs[i] = 103.0
        lows[i] = 97.0
    highs[12] = 101.0
    lows[12] = 90.0
    highs[13] = 101.0
    lows[13] = 89.0
    highs[16] = 104.0
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": np.full(n, 1000.0),
        }
    )


@pytest.fixture(scope="module")
def module():
    return _load_module()


@pytest.fixture(scope="module")
def signals(module):
    params = {
        "channel_period": 10,
        "require_ema_filter": False,
        "require_sma_filter": False,
        "use_money_management": False,
    }
    return module.generate_signals(_frame(), params)


def test_returns_four_tuple(signals):
    entries, exits, indicators, drawings = signals
    assert isinstance(entries, pd.Series) and entries.dtype == bool
    assert isinstance(exits, pd.Series) and exits.dtype == bool
    assert isinstance(indicators, dict)
    assert isinstance(drawings, list)


def test_long_limit_entry_at_lower_bound(signals):
    entries, _, indicators, _ = signals
    # Signal-Bar 11 -> Limit-Kauf bei lower[11]=97, Fill-Bar 12 (L=90).
    assert bool(entries.iloc[11])
    row = indicators
    assert row["direction"].iloc[11] == "LONG"
    assert row["entry_price"].iloc[11] == pytest.approx(97.0)
    assert row["entry_order_type"].iloc[11] == "limit"
    assert row["entry_expiry_bars"].iloc[11] == pytest.approx(1.0)
    assert row["lower_channel"].iloc[11] == pytest.approx(97.0)
    assert row["upper_channel"].iloc[11] == pytest.approx(103.0)


def test_long_exit_at_upper_bound_on_first_reaching_bar(signals):
    _, exits, indicators, _ = signals
    # LONG-Position ab Fill-Bar 12; erster Bar mit High >= upper=103 ist
    # Bar 14 (breiter Bar H=103) -> Level-Exit zu 103, Grund channel_upper.
    assert not bool(exits.iloc[:14].any())
    assert bool(exits.iloc[14])
    assert indicators["exit_order_type"].iloc[14] == "level"
    assert indicators["exit_price"].iloc[14] == pytest.approx(103.0)
    assert indicators["exit_reason"].iloc[14] == "channel_upper"


def test_direction_pick_prefers_next_bar_reachability(signals):
    entries, _, indicators, _ = signals
    # Bar 14 ist nach dem Long-Exit flat: Bar 15 erreicht weder 89 noch
    # 103 -> Fallback auf Naehe zum Close (100): upper 103 ist naeher
    # als lower 89 -> SHORT (fillt Bar 16, H=104 >= 103).
    assert bool(entries.iloc[14])
    assert indicators["direction"].iloc[14] == "SHORT"
    assert indicators["entry_price"].iloc[14] == pytest.approx(103.0)


def test_short_exit_at_lower_bound(signals):
    _, exits, indicators, _ = signals
    # SHORT-Position ab Fill-Bar 16; Exit-Level = lower+spread = 89, das
    # erst Bar 24 (L=97, lower-Fenster wieder bei 97) erreicht.
    short_exit = exits.iloc[16:].idxmax() if exits.iloc[16:].any() else None
    assert short_exit == 24
    assert indicators["exit_reason"].iloc[24] == "channel_lower"
    assert indicators["exit_price"].iloc[24] == pytest.approx(97.0)


def test_sizing_columns_only_on_entry_bars(signals):
    _, _, indicators, _ = signals
    entry_bars = indicators["direction"].notna()
    assert entry_bars.any()
    assert indicators["stop_distance"].notna().sum() == int(entry_bars.sum())
    assert (indicators["stop_distance"][entry_bars] > 0).all()
    assert indicators["sizing_sl_price"].notna().sum() == int(entry_bars.sum())


def test_filters_block_entries(module):
    frame = _frame()
    # EMA(3) auf flachen Closes = 100; Long-Level 97 < EMA, Short-Level
    # 103 > EMA -> beide Seiten blockiert.
    params = {
        "channel_period": 10,
        "require_ema_filter": True,
        "ema_period": 3,
        "require_sma_filter": False,
        "use_money_management": False,
    }
    entries, exits, _, _ = module.generate_signals(frame, params)
    assert not bool(entries.any())
    assert not bool(exits.any())


def test_sma_filter_blocks_entries(module):
    params = {
        "channel_period": 10,
        "require_ema_filter": False,
        "require_sma_filter": True,
        "sma_period": 3,
        "use_money_management": False,
    }
    entries, _, _, _ = module.generate_signals(_frame(), params)
    assert not bool(entries.any())


def test_long_only_suppresses_short_picks(module):
    params = {
        "channel_period": 10,
        "trade_direction": "long_only",
        "require_ema_filter": False,
        "require_sma_filter": False,
        "use_money_management": False,
    }
    entries, _, indicators, _ = module.generate_signals(_frame(), params)
    picked = indicators["direction"].dropna()
    assert (picked == "LONG").all()
    assert bool(entries.any())


def test_invalid_direction_raises(module):
    with pytest.raises(ValueError, match="trade_direction"):
        module.generate_signals(_frame(), {"trade_direction": "sideways"})


def test_strategy_meta_contract(module):
    meta = module.STRATEGY_META
    assert meta["name"] == "price_channel_bidirectional"
    assert meta["engine"] == "native"
    params = meta["parameters"]
    for key in (
        "channel_period",
        "trade_direction",
        "ema_period",
        "require_ema_filter",
        "sma_period",
        "require_sma_filter",
        "use_money_management",
        "risk_percent",
        "atr_period",
        "atr_multiplier",
        "fixed_risk_amount",
    ):
        assert key in params
