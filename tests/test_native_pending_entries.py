"""Pending entry orders (stop/limit) in the native engine (#525, #511).

Contract pinned here (docs/cross-engine-backtest-contract.md §1):

- Signal keys on an entry bar: ``entry_order_type`` in
  ``{"market", "stop", "limit"}`` (default ``market``), ``entry_price`` as the
  pending level, ``entry_stop`` as the legacy vectorbt spelling that maps to a
  stop order, and ``entry_expiry_bars`` / ``entry_expiry_time`` as optional
  expiry.
- Fill sides (#483): buy stop/limit trigger and fill on the ASK, sell
  stop/limit on the BID. On frames without ask columns the ask is
  ``bid + spread_price_col`` when configured, else the bid.
- A stop fills at its level, or at the bar's open on the order's side when
  the bar opens beyond the level (gap through). A limit fills at its level,
  or at the open when the bar opens better than the level.
- A pending order placed on bar *t* may fill from bar *t+1* on; protective
  SL/TP on the fill bar resolve through the existing intrabar machinery.
- Lifecycle: expiry, cancel by an opposite entry signal, replace by a new
  pending order for the same symbol+side (at most one pending entry per
  side).
- Sizing runs at the fill price; trades record the order type and the
  requested vs filled price; expired/cancelled orders are counted in stats.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engine_pkg.orders import Order, OrderType
from runner.engines import contract
from runner.engines.base import BacktestConfig
from tests.helpers import with_zero_fees

SPREAD = 0.5


def _config(**overrides: Any) -> BacktestConfig:
    payload: dict[str, Any] = {
        "strategy_name": "pending_entries",
        "symbols": ["TEST"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-10",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
    }
    payload.update(overrides)
    return BacktestConfig(**with_zero_fees(payload))


def _frame(
    bars: list[tuple[float, float, float, float]],
    *,
    freq: str = "h",
    two_sided: bool = False,
    ask_bars: list[tuple[float, float, float, float]] | None = None,
) -> pd.DataFrame:
    """Bid-bar frame; ``ask_*`` columns carry ``ask_bars`` (default bid + spread)."""
    stamps = pd.date_range("2024-01-01", periods=len(bars), freq=freq, tz="UTC")
    data: dict[str, Any] = {
        "timestamp": stamps,
        "open": [bar[0] for bar in bars],
        "high": [bar[1] for bar in bars],
        "low": [bar[2] for bar in bars],
        "close": [bar[3] for bar in bars],
        "volume": [1000.0] * len(bars),
    }
    if two_sided:
        source = ask_bars if ask_bars is not None else bars
        for index, name in enumerate(("open", "high", "low", "close")):
            if ask_bars is None:
                data[f"ask_{name}"] = [bar[index] + SPREAD for bar in source]
            else:
                data[f"ask_{name}"] = [bar[index] for bar in source]
    return pd.DataFrame(data)


def _flat_bars(count: int, price: float = 100.0, *, wick: float = 0.2) -> list:
    return [(price, price + wick, price - wick, price) for _ in range(count)]


def _signal_frame(
    df: pd.DataFrame,
    *,
    signal_bars: dict[int, dict[str, Any]],
    direction: str = "LONG",
) -> pd.DataFrame:
    """A signals DataFrame: entries/exits False except ``signal_bars``."""
    out = pd.DataFrame(index=df.index)
    out["entries"] = False
    out["exits"] = False
    out["direction"] = direction
    keys = sorted({key for fields in signal_bars.values() for key in fields})
    for key in keys:
        out[key] = pd.Series(index=df.index, dtype=object)
    for idx, fields in signal_bars.items():
        out.loc[idx, "entries"] = True
        for key, value in fields.items():
            out.loc[idx, key] = value
    return out


def _run(
    data: pd.DataFrame,
    signal_bars: dict[int, dict[str, Any]],
    *,
    direction: str = "LONG",
    intrabar: pd.DataFrame | None = None,
    **config_overrides: Any,
):
    def strategy_fn(df: pd.DataFrame, params: dict):
        # DataFrame output: entries/exits plus the signal-key columns.
        return _signal_frame(df, signal_bars=signal_bars, direction=direction)

    engine = TradeEngine(
        _config(**config_overrides), symbol="TEST", intrabar_data=intrabar
    )
    return engine.run(data, strategy_fn)


def _entry_stop_fields(level: float, **extra: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"entry_stop": level, "sl_price": level - 5.0}
    fields.update(extra)
    return fields


# ─── Contract: entry_stop maps to a stop order ────────────────────────────────


def test_entry_stop_maps_to_buy_stop_filling_at_level() -> None:
    """``entry_stop`` alone implies a stop entry at that level (#525/#511)."""
    bars = [*_flat_bars(3), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    data = _frame(bars)
    result = _run(data, {0: _entry_stop_fields(105.0)})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.entry_time == data.iloc[3]["timestamp"].isoformat()
    fill = trade.meta["entry_fill"]
    assert fill["order_type"] == "stop"
    assert fill["requested_price"] == pytest.approx(105.0)
    assert fill["price"] == pytest.approx(105.0)


def test_entry_order_type_and_entry_price_drive_a_limit_order() -> None:
    bars = [*_flat_bars(2), (100.0, 100.3, 94.0, 99.0), *_flat_bars(3)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 95.0, "sl_price": 90.0}},
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(95.0)
    assert trade.meta["entry_fill"]["order_type"] == "limit"
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(95.0)


def test_explicit_market_order_type_keeps_next_open_fill() -> None:
    bars = _flat_bars(6)
    data = _frame(bars)
    result = _run(data, {0: {"entry_order_type": "market", "entry_price": 105.0}})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.meta["entry_fill"]["order_type"] == "market"
    # market ignores the pending level: fills at bar 1's open
    assert trade.entry_price == pytest.approx(float(data.iloc[1]["open"]))
    assert trade.entry_time == data.iloc[1]["timestamp"].isoformat()


# ─── Earliest fill t+1 ────────────────────────────────────────────────────────


def test_pending_order_cannot_fill_on_its_signal_bar() -> None:
    """Bar 0 already trades through the level; the fill must wait for bar 1."""
    bars = [(100.0, 106.0, 99.0, 100.5), *_flat_bars(2), (100.0, 106.0, 99.0, 100.5)]
    data = _frame(bars)
    result = _run(data, {0: _entry_stop_fields(105.0)})

    assert len(result.trades) == 1
    # bar 0 touched the level but is the creation bar; bar 1 does not touch,
    # so the first eligible fill is bar 3.
    assert result.trades[0].entry_time == data.iloc[3]["timestamp"].isoformat()


# ─── Bid/ask fill sides (#483 table) ─────────────────────────────────────────


def test_buy_stop_triggers_and_fills_on_the_ask() -> None:
    """Two-sided frame: only the ASK range reaching the level triggers a buy."""
    # Flat bars: bid_high 100.2 -> ask_high 100.7. Level 100.8 sits above
    # every flat ask but below the touch bar's ask_high (100.4 + 0.5 = 100.9)
    # while its bid_high (100.4) stays below — only the ask can trigger.
    bid = [*_flat_bars(3), (100.0, 100.4, 99.8, 100.2), *_flat_bars(2)]
    data = _frame(bid, two_sided=True)
    result = _run(data, {0: _entry_stop_fields(100.8)})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(100.8)
    assert trade.entry_time == data.iloc[3]["timestamp"].isoformat()


def test_buy_limit_triggers_on_the_ask_not_the_bid() -> None:
    """A buy limit must NOT fill on a bid-only touch of its level."""
    fields = {0: {"entry_order_type": "limit", "entry_price": 99.6, "sl_price": 95.0}}
    # bar 3: bid_low 99.4 <= 99.6 but ask_low 99.9 > 99.6 -> no fill.
    bid = [*_flat_bars(3), (100.0, 100.2, 99.4, 100.0), *_flat_bars(2)]
    assert _run(_frame(bid, two_sided=True), fields).trades == []

    # bar 4: bid_low 99.0 -> ask_low 99.5 <= 99.6 -> fill at the level.
    bid[4] = (100.0, 100.2, 99.0, 100.0)
    result = _run(_frame(bid, two_sided=True), fields)
    assert len(result.trades) == 1
    assert result.trades[0].entry_price == pytest.approx(99.6)


def test_sell_stop_triggers_and_fills_on_the_bid() -> None:
    """Two-sided frame: the BID range triggers a sell stop; fill is bid-side."""
    # bar 3: bid_low 99.4 <= 99.6 triggers; ask_low 99.9 would not.
    bid = [*_flat_bars(3), (100.0, 100.2, 99.4, 100.0), *_flat_bars(2)]
    data = _frame(bid, two_sided=True)
    result = _run(
        data,
        {
            0: {
                "entry_order_type": "stop",
                "entry_price": 99.6,
                "sl_price": 104.0,
            }
        },
        direction="SHORT",
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.direction == "SHORT"
    assert trade.entry_price == pytest.approx(99.6)
    assert trade.entry_time == data.iloc[3]["timestamp"].isoformat()


def test_sell_limit_fills_on_the_bid_at_level() -> None:
    bid = [*_flat_bars(2), (100.0, 100.7, 99.8, 100.2), *_flat_bars(2)]
    data = _frame(bid, two_sided=True)
    result = _run(
        data,
        {
            0: {
                "entry_order_type": "limit",
                "entry_price": 100.6,
                "sl_price": 105.0,
            }
        },
        direction="SHORT",
    )

    assert len(result.trades) == 1
    # bid_high 100.7 >= 100.6 triggers on the bid; ask_high 101.2 also does,
    # but the fill is the bid level itself (no spread on top).
    assert result.trades[0].entry_price == pytest.approx(100.6)


# ─── Gap-through and better-than-level fills ─────────────────────────────────


def test_buy_stop_gap_through_open_fills_at_the_open() -> None:
    bars = [*_flat_bars(2), (106.0, 107.0, 105.5, 106.5), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(data, {0: _entry_stop_fields(105.0)})

    assert len(result.trades) == 1
    trade = result.trades[0]
    # The bar opens beyond the stop: fill at the open, not the level.
    assert trade.entry_price == pytest.approx(106.0)
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(105.0)
    assert trade.meta["entry_fill"]["price"] == pytest.approx(106.0)


def test_sell_stop_gap_through_open_fills_at_the_open() -> None:
    bars = [*_flat_bars(2), (94.0, 95.0, 93.0, 94.5), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 95.0, "sl_price": 100.0}},
        direction="SHORT",
    )

    assert len(result.trades) == 1
    assert result.trades[0].entry_price == pytest.approx(94.0)


def test_buy_limit_open_better_than_level_fills_at_the_open() -> None:
    """A buy limit is marketable at a lower open: fill at the open."""
    bars = [*_flat_bars(2), (94.0, 94.5, 93.5, 94.2), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 95.0, "sl_price": 90.0}},
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(94.0)
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(95.0)


def test_sell_limit_open_better_than_level_fills_at_the_open() -> None:
    bars = [*_flat_bars(2), (106.0, 107.0, 105.5, 106.5), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 105.0, "sl_price": 110.0}},
        direction="SHORT",
    )

    assert len(result.trades) == 1
    assert result.trades[0].entry_price == pytest.approx(106.0)


def test_buy_limit_open_above_level_still_fills_at_the_level() -> None:
    """A buy limit gapping UP through its level keeps the level fill: the
    open is worse than the limit, so price must trade down to it."""
    bars = [*_flat_bars(2), (97.0, 98.0, 94.0, 96.0), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 95.0, "sl_price": 90.0}},
    )
    # bar 2 opens at 97 (above the 95 limit) but trades down to 94: the
    # resting limit fills at 95, never at the worse open.
    assert len(result.trades) == 1
    assert result.trades[0].entry_price == pytest.approx(95.0)


def test_buy_limit_does_not_fill_when_price_never_reaches_it() -> None:
    bars = [*_flat_bars(2), (97.0, 98.0, 96.0, 97.5), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 95.0, "sl_price": 90.0}},
    )
    # low 96 stays above the 95 limit -> no fill
    assert result.trades == []


# ─── Gap-through fills on two-sided data (#472) ──────────────────────────────
#
# On a two-sided frame the gap-through open is the open on the order's own
# side: the ASK open for buys, the BID open for sells. ask = bid + 0.5 on
# these frames, so a fill on the wrong side lands 0.5 away from the asserted
# price and fails.


def test_buy_stop_gap_through_open_fills_at_the_ask_open() -> None:
    """The bar's ask open (106.5) gaps above the 105 buy stop: the fill is the
    ask open — not the bid open (106.0) and not the level (105.0)."""
    bars = [*_flat_bars(2), (106.0, 107.0, 105.5, 106.5), *_flat_bars(2)]
    data = _frame(bars, two_sided=True)
    # Premise guard: the ask side must sit SPREAD above the bid, or a
    # wrong-side fill would satisfy the price assertions vacuously.
    assert (data["ask_open"] - data["open"]).round(6).eq(SPREAD).all()
    result = _run(data, {0: _entry_stop_fields(105.0)})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(106.5)
    assert trade.meta["entry_fill"]["price"] == pytest.approx(106.5)
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(105.0)
    # Sizing runs from the two-sided fill (106.5), not the level (105) or
    # the bid open (106): |106.5 - sl 100| = 6.5 -> qty = 1000 / 6.5.
    assert trade.quantity == pytest.approx((100_000 * 0.01) / abs(106.5 - 100.0))
    # An open fill triggers at the bar open, so the fill-bar SL/TP re-check
    # sees the whole post-open bar — no pessimistic whole-bar fallback.
    assert trade.meta["entry_fill"]["trigger_time"] == (
        data.iloc[2]["timestamp"].isoformat()
    )


def test_buy_limit_open_better_than_level_fills_at_the_ask_open() -> None:
    """The bar's ask open (94.5) gaps below the 99 buy limit: the limit is
    marketable at the open, so the fill is the ask open — not the bid open
    (94.0) and not the level (99.0)."""
    bars = [*_flat_bars(2), (94.0, 94.5, 93.5, 94.2), *_flat_bars(2)]
    data = _frame(bars, two_sided=True)
    assert (data["ask_open"] - data["open"]).round(6).eq(SPREAD).all()
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 99.0, "sl_price": 90.0}},
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(94.5)
    assert trade.meta["entry_fill"]["price"] == pytest.approx(94.5)
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(99.0)
    # Sizing base is the ask-open fill (94.5), not the level (99):
    # |94.5 - sl 90| = 4.5 -> qty = 1000 / 4.5.
    assert trade.quantity == pytest.approx((100_000 * 0.01) / abs(94.5 - 90.0))
    assert trade.meta["entry_fill"]["trigger_time"] == (
        data.iloc[2]["timestamp"].isoformat()
    )


def test_sell_stop_gap_through_open_fills_at_the_bid_open() -> None:
    """Mirror on the bid side: the bar's BID open (94.0) gaps below the 95
    sell stop -> fill at the bid open, not the ask open (94.5)."""
    bars = [*_flat_bars(2), (94.0, 96.0, 93.0, 94.5), *_flat_bars(2)]
    data = _frame(bars, two_sided=True)
    assert (data["ask_open"] - data["open"]).round(6).eq(SPREAD).all()
    result = _run(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 95.0, "sl_price": 110.0}},
        direction="SHORT",
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(94.0)
    assert trade.meta["entry_fill"]["price"] == pytest.approx(94.0)
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(95.0)
    # Sizing base is the bid-open fill (94.0), not the level (95):
    # |94.0 - sl 110| = 16 -> qty = 1000 / 16.
    assert trade.quantity == pytest.approx((100_000 * 0.01) / abs(94.0 - 110.0))
    assert trade.meta["entry_fill"]["trigger_time"] == (
        data.iloc[2]["timestamp"].isoformat()
    )


def test_sell_limit_open_better_than_level_fills_at_the_bid_open() -> None:
    """The bar's BID open (107.0) gaps above the 105 sell limit: the limit is
    marketable at the open -> fill at the bid open, not the ask open (107.5)."""
    bars = [*_flat_bars(2), (107.0, 108.0, 106.0, 107.5), *_flat_bars(2)]
    data = _frame(bars, two_sided=True)
    assert (data["ask_open"] - data["open"]).round(6).eq(SPREAD).all()
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 105.0, "sl_price": 115.0}},
        direction="SHORT",
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(107.0)
    assert trade.meta["entry_fill"]["price"] == pytest.approx(107.0)
    assert trade.meta["entry_fill"]["requested_price"] == pytest.approx(105.0)
    # Sizing base is the bid-open fill (107.0), not the level (105):
    # |107.0 - sl 115| = 8 -> qty = 1000 / 8.
    assert trade.quantity == pytest.approx((100_000 * 0.01) / abs(107.0 - 115.0))
    assert trade.meta["entry_fill"]["trigger_time"] == (
        data.iloc[2]["timestamp"].isoformat()
    )


def test_sell_limit_does_not_fill_on_an_ask_only_touch() -> None:
    """Mirror of the buy-limit bid-only-touch negative: the ASK high (101.3)
    reaches the 101 sell limit but the BID high (100.8) does not — a sell
    fills at the bid, so the order stays resting."""
    bars = [
        *_flat_bars(2),
        (100.0, 100.8, 99.8, 100.2),  # bid_high 100.8 < 101; ask_high 101.3 >= 101
        *_flat_bars(2),
    ]
    data = _frame(bars, two_sided=True)
    # Premise guards: the BID side never reaches 101, and only the crosser's
    # ASK does — if the flat bars' wick default ever widens past 101 the
    # test would pass without exercising the ask-only-touch path.
    assert data["high"].max() < 101.0
    assert data.iloc[2]["ask_high"] >= 101.0
    assert data["ask_high"].drop(2).max() < 101.0
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 101.0, "sl_price": 110.0}},
        direction="SHORT",
    )

    assert result.trades == []
    assert result.stats["pending_entry_orders"]["expired"] == 1


def test_buy_limit_does_not_fill_when_only_the_bid_reaches_the_level() -> None:
    """The bid open (99.5) and bid low (99.3) cross the 100 buy limit but the
    ASK open (100.2) and ask low (100.05) never do: a buy fills at the ask,
    so the order stays resting even though the bid book traded through."""
    bars = [*_flat_bars(2), (99.5, 100.4, 99.3, 100.0), *_flat_bars(2)]
    data = _frame(bars, two_sided=True)
    # Override only the crossing bar's ask; the rest keep _frame's bid + SPREAD.
    for column, value in zip(
        ("ask_open", "ask_high", "ask_low", "ask_close"),
        (100.2, 100.9, 100.05, 100.5),
        strict=True,
    ):
        data.loc[2, column] = value
    # Premise guards: pin the overridden ask bar and the invariant that no
    # ask price reaches the 100 level while the bid book trades through it.
    assert data.iloc[2]["ask_low"] == pytest.approx(100.05)
    assert data["ask_low"].min() > 100.0
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 100.0, "sl_price": 90.0}},
    )

    assert result.trades == []
    assert result.stats["pending_entry_orders"]["expired"] == 1


# ─── Same-bar entry + protective exits ────────────────────────────────────────


def test_pending_entry_and_stop_loss_same_bar() -> None:
    """The fill bar itself trades through the protective stop: the existing
    intrabar resolution handles entry+SL on one bar (stop-first)."""
    # bar 3: high 106 triggers the 105 stop-entry; low 99 hits sl_price 100.
    bars = [*_flat_bars(3), (100.0, 106.0, 99.0, 102.0), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(data, {0: _entry_stop_fields(105.0)})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.exits[-1].reason == "stop_loss"
    assert trade.exits[-1].time == data.iloc[3]["timestamp"].isoformat()


def test_pending_entry_and_take_profit_same_bar() -> None:
    bars = [*_flat_bars(3), (100.0, 106.0, 99.8, 105.5), *_flat_bars(2)]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 105.0, "take_profit": 106.0}},
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    # no stop published -> fallback sizing; TP at 106 reached on the fill bar
    assert trade.exits[-1].reason in {"tp", "take_profit", "tp1"}


# ─── Lifecycle: expiry ────────────────────────────────────────────────────────


def test_expiry_bars_drops_an_unfilled_order() -> None:
    bars = [*_flat_bars(3), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    data = _frame(bars)
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, entry_expiry_bars=1)},
    )
    # only bar 1 is eligible; the touch on bar 3 is past expiry -> no trade
    assert result.trades == []
    assert result.stats["pending_entry_orders"]["expired"] == 1


def test_expiry_bars_still_fills_within_window() -> None:
    bars = [*_flat_bars(2), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    data = _frame(bars)
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, entry_expiry_bars=2)},
    )
    assert len(result.trades) == 1
    assert result.trades[0].entry_time == data.iloc[2]["timestamp"].isoformat()


def test_expiry_time_drops_an_unfilled_order() -> None:
    bars = [*_flat_bars(2), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    data = _frame(bars)
    expiry = data.iloc[2]["timestamp"].isoformat()
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, entry_expiry_time=expiry)},
    )
    # expiry == bar2's timestamp: bar 2 is already past it, only bar 1 eligible
    assert result.trades == []
    assert result.stats["pending_entry_orders"]["expired"] == 1


# ─── Lifecycle: cancel and replace ────────────────────────────────────────────


def test_opposite_entry_signal_cancels_a_pending_order() -> None:
    bars = [*_flat_bars(2), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = pd.DataFrame(index=df.index)
        signals["entries"] = False
        signals["exits"] = False
        signals["direction"] = pd.Series(index=df.index, dtype=object)
        signals.loc[0, "entries"] = True
        signals.loc[0, "direction"] = "LONG"
        signals["entry_stop"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "entry_stop"] = 105.0
        signals["sl_price"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "sl_price"] = 100.0
        # bar 1: opposite (SHORT) market entry cancels the pending LONG stop
        signals.loc[1, "entries"] = True
        signals.loc[1, "direction"] = "SHORT"
        return signals

    result = TradeEngine(_config(), symbol="TEST").run(data, strategy_fn)

    # the SHORT market order fills at bar 2's open; the LONG stop never does
    assert len(result.trades) == 1
    assert result.trades[0].direction == "SHORT"
    assert result.stats["pending_entry_orders"]["cancelled"] == 1


def test_new_pending_order_replaces_same_side_pending() -> None:
    bars = [
        *_flat_bars(1),
        # bar 1 stays below the 105 level so the first order survives to be
        # replaced; the replacement signal lands on this same bar.
        (100.0, 104.0, 99.8, 100.0),
        *_flat_bars(1),
        (100.0, 111.0, 99.8, 100.5),
        *_flat_bars(2),
    ]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = pd.DataFrame(index=df.index)
        signals["entries"] = False
        signals["exits"] = False
        signals["direction"] = "LONG"
        signals["entry_order_type"] = pd.Series(index=df.index, dtype=object)
        signals["entry_price"] = pd.Series(index=df.index, dtype=float)
        signals["sl_price"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "entries"] = True
        signals.loc[0, "entry_order_type"] = "stop"
        signals.loc[0, "entry_price"] = 105.0
        signals.loc[0, "sl_price"] = 100.0
        # bar 1: replace with a higher stop BEFORE any bar can touch 105
        signals.loc[1, "entries"] = True
        signals.loc[1, "entry_order_type"] = "stop"
        signals.loc[1, "entry_price"] = 110.0
        signals.loc[1, "sl_price"] = 100.0
        return signals

    result = TradeEngine(_config(), symbol="TEST").run(data, strategy_fn)

    assert len(result.trades) == 1
    trade = result.trades[0]
    # the 105 order was replaced; the fill is the 110 level on bar 3
    assert trade.entry_price == pytest.approx(110.0)
    assert trade.entry_time == data.iloc[3]["timestamp"].isoformat()
    assert result.stats["pending_entry_orders"]["cancelled"] == 1


# ─── Sizing at fill ───────────────────────────────────────────────────────────


def test_pending_entry_sizes_from_the_fill_price_and_stop_distance() -> None:
    bars = [*_flat_bars(2), (106.0, 107.0, 105.5, 106.5), *_flat_bars(3)]
    data = _frame(bars)
    # gap-through fill at 106; sl at 101 -> distance 5 -> qty = 1000/5 = 200
    result = _run(data, {0: _entry_stop_fields(105.0)})

    # entry_stop fields set sl_price = level - 5 = 100 -> distance |106-100| = 6
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(106.0)
    expected_qty = (100_000 * 0.01) / abs(106.0 - 100.0)
    assert trade.quantity == pytest.approx(expected_qty)


def test_pending_fill_landing_on_its_stop_is_skipped_not_sized() -> None:
    """A better-than-level fill can land exactly on the protective stop —
    a zero risk distance. The fill is refused loudly (like the MARKET
    path's invalid-sizing-stop skip) instead of crashing the risk engine."""
    bars = [
        *_flat_bars(1),
        # Bar 1 opens at 100 — below the 105 buy limit, so the limit is
        # marketable at the open and fills at 100, exactly on sl_price.
        (100.0, 106.0, 99.5, 105.0),
        *_flat_bars(3),
    ]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 105.0,
             "sl_price": 100.0}},
    )
    assert result.trades == []
    pending_stats = result.stats["pending_entry_orders"]
    assert pending_stats["filled"] == 0
    assert pending_stats["skipped"] == 1
    # #801: the flat-stop refusal is visibly marked in the result.
    assert result.stats[contract.REJECTED_SIGNALS_KEY] == {
        "count": 1,
        "entries": [
            {
                "time": data.iloc[1]["timestamp"].isoformat(),
                "symbol": "TEST",
                "reason": "stop_equals_entry",
            }
        ],
    }


def test_pending_creation_with_stop_equal_to_level_is_refused_and_others_fill() -> None:
    # #801: a pending order whose stop equals its sizing entry (the pending
    # level) is refused at creation; the rest of the run continues.
    bars = [
        *_flat_bars(2),
        *_flat_bars(1),
        (100.0, 100.2, 98.5, 100.0),  # bar 3: touches the 99 limit
        *_flat_bars(2),
    ]
    data = _frame(bars)
    result = _run(
        data,
        {
            0: {"entry_order_type": "limit", "entry_price": 99.0, "sl_price": 99.0},
            2: {"entry_order_type": "limit", "entry_price": 99.0, "sl_price": 90.0},
        },
    )

    assert len(result.trades) == 1
    assert result.trades[0].entry_price == pytest.approx(99.0)
    assert result.stats["pending_entry_orders"]["filled"] == 1
    assert result.stats[contract.REJECTED_SIGNALS_KEY] == {
        "count": 1,
        "entries": [
            {
                "time": data.iloc[0]["timestamp"].isoformat(),
                "symbol": "TEST",
                "reason": "stop_equals_entry",
            }
        ],
    }


# ─── Reporting ────────────────────────────────────────────────────────────────


def test_pending_entry_stats_count_filled_expired_cancelled() -> None:
    bars = [
        *_flat_bars(2),
        # bar 2: nothing touches 105, so order A (expiry_bars=1) is already
        # dead by now; order B rests at 110.
        (100.0, 104.0, 99.8, 100.0),
        # bar 3: stays below 110 so B is replaced by C at 112 on this bar.
        (100.0, 108.0, 99.8, 100.0),
        # bar 4: reaches 112 -> C fills.
        (100.0, 113.0, 99.8, 100.5),
        *_flat_bars(1),
    ]
    data = _frame(bars)

    def stop_fields(level: float, **extra: Any) -> dict[str, Any]:
        return {"entry_order_type": "stop", "entry_price": level,
                "sl_price": level - 5.0, **extra}

    result = _run(
        data,
        {
            0: stop_fields(105.0, entry_expiry_bars=1),
            2: stop_fields(110.0),
            3: stop_fields(112.0),
        },
    )
    stats = result.stats["pending_entry_orders"]
    assert stats["expired"] == 1
    assert stats["cancelled"] == 1  # the 110 order replaced by the 112 order
    assert stats["filled"] == 1


# ─── Validation ───────────────────────────────────────────────────────────────


def test_unknown_entry_order_type_is_refused() -> None:
    data = _frame(_flat_bars(4))
    with pytest.raises(ValueError, match="entry_order_type"):
        _run(data, {0: {"entry_order_type": "bogus"}})


def test_pending_order_type_without_a_level_is_refused() -> None:
    data = _frame(_flat_bars(4))
    with pytest.raises(ValueError, match=r"entry_price|entry_stop|level"):
        _run(data, {0: {"entry_order_type": "stop", "sl_price": 95.0}})


def test_invalid_expiry_bars_is_refused() -> None:
    data = _frame(_flat_bars(4))
    signals = {0: _entry_stop_fields(105.0, entry_expiry_bars=0)}
    with pytest.raises(ValueError, match="entry_expiry_bars"):
        _run(data, signals)


def test_unfilled_pending_entries_expire_at_end_of_data() -> None:
    data = _frame(_flat_bars(4))
    result = _run(data, {0: _entry_stop_fields(105.0)})
    assert result.trades == []
    assert result.stats["pending_entry_orders"]["expired"] == 1


# ─── Sizing-only stops on pending fills ───────────────────────────────────────


def test_pending_fill_uses_sizing_only_stop_for_quantity() -> None:
    """A pending order sized from ``sizing_sl_price`` (no protective stop)
    must re-size at the fill from that same sizing stop — the MARKET path's
    ``_sizing_only_stop`` rule applies to LIMIT/STOP fills too."""
    bars = [
        *_flat_bars(3),
        (100.0, 106.0, 99.8, 100.5),  # bar 3: touches the 105 stop -> fills
        *_flat_bars(3),
    ]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = pd.DataFrame(index=df.index)
        signals["entries"] = False
        signals["exits"] = False
        signals["direction"] = "LONG"
        signals["entry_stop"] = pd.Series(index=df.index, dtype=float)
        signals["sizing_sl_price"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "entries"] = True
        signals.loc[0, "entry_stop"] = 105.0
        signals.loc[0, "sizing_sl_price"] = 95.0
        signals.loc[5, "exits"] = True
        return signals

    result = TradeEngine(_config(), symbol="TEST").run(data, strategy_fn)

    assert len(result.trades) == 1
    trade = result.trades[0]
    # fill 105, sizing stop 95 -> risk distance 10 -> qty = 1000 / 10 = 100
    assert trade.quantity == pytest.approx(100.0)
    assert trade.meta["sizing_stop_loss"] == pytest.approx(95.0)


def test_failed_entry_signal_does_not_cancel_resting_pendings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation is atomic with order creation (#525): an opposite-direction
    signal that cannot be sized leaves the resting pending order alone."""
    bars = [
        *_flat_bars(1),
        (100.0, 100.2, 99.8, 100.0),  # bar 1: opposite SHORT signal, unsizeable
        *_flat_bars(1),
        (100.0, 106.0, 99.8, 100.5),  # bar 3: touches the 105 stop -> fills
        *_flat_bars(2),
    ]
    data = _frame(bars)

    real_size = TradeEngine._calculate_position_size

    def fake_size(self: TradeEngine, **kwargs: Any) -> float:
        if kwargs.get("direction") == "SHORT":
            return 0.0
        return real_size(self, **kwargs)

    monkeypatch.setattr(TradeEngine, "_calculate_position_size", fake_size)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = pd.DataFrame(index=df.index)
        signals["entries"] = False
        signals["exits"] = False
        signals["direction"] = pd.Series(index=df.index, dtype=object)
        signals["entry_stop"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "entries"] = True
        signals.loc[0, "direction"] = "LONG"
        signals.loc[0, "entry_stop"] = 105.0
        # bar 1: opposite-direction MARKET entry — patched to size to zero
        signals.loc[1, "entries"] = True
        signals.loc[1, "direction"] = "SHORT"
        return signals

    result = TradeEngine(_config(), symbol="TEST").run(data, strategy_fn)

    # the LONG stop filled at bar 3; the failed SHORT signal cancelled nothing
    assert len(result.trades) == 1
    assert result.trades[0].direction == "LONG"
    assert result.stats["pending_entry_orders"]["cancelled"] == 0


def test_market_order_does_not_replace_a_same_side_pending() -> None:
    """MARKET orders are not pending-order replacements (#525): a same-side
    market signal leaves the resting pending entry alive to expire."""
    bars = [
        *_flat_bars(1),
        *_flat_bars(1),  # bar 1: same-side MARKET entry signal
        *_flat_bars(4),  # 105 is never touched -> pending expires at end
    ]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = pd.DataFrame(index=df.index)
        signals["entries"] = False
        signals["exits"] = False
        signals["direction"] = "LONG"
        signals["entry_stop"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "entries"] = True
        signals.loc[0, "entry_stop"] = 105.0
        signals.loc[1, "entries"] = True  # MARKET (no order type)
        return signals

    result = TradeEngine(_config(), symbol="TEST").run(data, strategy_fn)

    pending_stats = result.stats["pending_entry_orders"]
    assert pending_stats["cancelled"] == 0
    assert pending_stats["expired"] == 1
    # the market order filled; the pending stop never did
    assert len(result.trades) == 1


# ─── Protective stop from stop_distance ───────────────────────────────────────


def test_pending_stop_entry_with_stop_distance_arms_a_live_stop() -> None:
    """A ``stop_distance``-only signal must still place a live protective stop
    on the filled position (#525): the MARKET-only conversion left pending
    positions bare."""
    bars = [
        *_flat_bars(3),
        (100.0, 106.0, 99.8, 100.5),  # bar 3: touches the 105 stop -> fills
        *_flat_bars(2),
        (100.0, 100.2, 90.0, 95.0),  # bar 6: trades through the 95 stop
        *_flat_bars(1),
    ]
    data = _frame(bars)
    result = _run(data, {0: {"entry_stop": 105.0, "stop_distance": 10.0}})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(105.0)
    # fill 105 - distance 10 -> protective stop at 95, and it must be live
    assert trade.stop_loss == pytest.approx(95.0)
    assert trade.exits[-1].reason == "stop_loss"


def test_pending_limit_entry_with_stop_distance_arms_a_live_stop() -> None:
    bars = [
        *_flat_bars(2),
        (100.0, 100.3, 94.0, 99.0),  # bar 2: ask_low reaches the 95 limit
        *_flat_bars(2),
        (99.0, 99.2, 80.0, 90.0),  # bar 5: bid trades through the 85 stop
        *_flat_bars(1),
    ]
    data = _frame(bars)
    result = _run(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 95.0,
             "stop_distance": 10.0}},
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(95.0)
    assert trade.stop_loss == pytest.approx(85.0)
    assert trade.exits[-1].reason == "stop_loss"


def test_pending_fill_sized_to_zero_counts_as_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending fill whose fill-time sizing yields quantity <= 0 is consumed
    AND counted in ``skipped`` — same as the degenerate-stop guard."""
    bars = [
        *_flat_bars(3),
        (100.0, 106.0, 99.8, 100.5),  # bar 3: fills the 105 stop
        *_flat_bars(2),
    ]
    data = _frame(bars)

    real_size = TradeEngine._calculate_position_size

    def fake_size(self: TradeEngine, **kwargs: Any) -> float:
        # Creation passes no ``exclude_order``; the fill-time re-size does.
        if kwargs.get("exclude_order") is not None:
            return 0.0
        return real_size(self, **kwargs)

    monkeypatch.setattr(TradeEngine, "_calculate_position_size", fake_size)

    result = _run(data, {0: _entry_stop_fields(105.0)})

    assert result.trades == []
    assert result.stats["pending_entry_orders"]["skipped"] == 1
    assert result.stats["pending_entry_orders"]["filled"] == 0


def test_market_order_on_the_final_bar_is_logged_not_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A MARKET order created on the last bar has no next open: it is dropped
    with a warning, not silently and not counted as an expired pending entry."""
    import logging

    data = _frame(_flat_bars(3))
    with caplog.at_level(logging.WARNING):
        result = _run(data, {2: {}})

    assert result.trades == []
    assert result.stats["pending_entry_orders"]["expired"] == 0
    assert any("MARKET order(s) never filled" in r.message for r in caplog.records)


def test_huge_entry_expiry_bars_is_refused_as_a_value_error() -> None:
    """``float(10**400)`` raises OverflowError — it must surface as the same
    named ValueError as every other bad ``entry_expiry_bars``."""
    data = _frame(_flat_bars(4))
    fields = _entry_stop_fields(105.0, entry_expiry_bars=10**400)
    with pytest.raises(ValueError, match="entry_expiry_bars"):
        _run(data, {0: fields})


def test_order_dataclass_is_keyword_only() -> None:
    """``Order`` is ``kw_only``: a positional construction (the pre-#525
    field order) must fail loudly instead of mis-binding lifecycle fields."""
    from runner.engine_pkg.orders import Order, OrderType

    with pytest.raises(TypeError):
        Order("TEST", "LONG", OrderType.MARKET, 0, "2024-01-01T00:00:00+00:00", 1.0)


def test_order_type_string_coercion_strips_and_lowers() -> None:
    """``Order`` coerces padded/mixed-case spellings the same way the
    engine's ``_entry_order_type`` parses them."""
    from runner.engine_pkg.orders import Order, OrderType

    order = Order(
        symbol="TEST",
        direction="LONG",
        order_type=" Stop ",
        created_index=0,
        created_time="2024-01-01T00:00:00+00:00",
        quantity=1.0,
    )
    assert order.order_type is OrderType.STOP


def test_pending_orders_list_identity_survives_retirement() -> None:
    """Retirement mutates ``engine.pending_orders`` in place: a held
    reference must never keep seeing cancelled orders as still resting."""
    bars = [
        *_flat_bars(1),
        *_flat_bars(1),  # bar 1: opposite-direction signal retires the LONG stop
        *_flat_bars(3),
        (100.0, 106.0, 99.8, 100.5),  # bar 4: would touch the 105 level
        *_flat_bars(1),
    ]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = pd.DataFrame(index=df.index)
        signals["entries"] = False
        signals["exits"] = False
        signals["direction"] = pd.Series(index=df.index, dtype=object)
        signals["entry_stop"] = pd.Series(index=df.index, dtype=float)
        signals["sl_price"] = pd.Series(index=df.index, dtype=float)
        signals.loc[0, "entries"] = True
        signals.loc[0, "direction"] = "LONG"
        signals.loc[0, "entry_stop"] = 105.0
        signals.loc[0, "sl_price"] = 95.0
        signals.loc[1, "entries"] = True
        signals.loc[1, "direction"] = "SHORT"
        signals.loc[1, "sl_price"] = 105.0
        return signals

    engine = TradeEngine(_config(), symbol="TEST")
    original_fill = engine._fill_pending_orders
    seen: list[list] = []

    def spy(row: pd.Series, i: int, next_time: Any = None) -> None:
        seen.append(engine.pending_orders)
        original_fill(row, i, next_time)

    engine._fill_pending_orders = spy  # type: ignore[method-assign]
    result = engine.run(data, strategy_fn)

    # every _fill_pending_orders call saw the SAME list object
    assert seen
    assert all(ref is seen[0] for ref in seen)
    # the LONG stop was cancelled by the opposite-direction SHORT signal
    assert result.stats["pending_entry_orders"]["cancelled"] == 1


# ─── Fill-bar SL/TP chronology after a mid-bar pending fill (#528) ──────────


def _m1_subbars(
    bar_open: str,
    specs: list[tuple[float, float, float, float]],
    *,
    freq: str = "15min",
    ask_specs: list[tuple[float, float, float, float]] | None = None,
) -> pd.DataFrame:
    """Intrabar frame covering one H1 bar; ``specs`` are (o, h, l, c).

    ``ask_specs`` adds explicit ``ask_*`` columns (two-sided intrabar rows);
    without them the rows are bid-only and the ask side derives to the bid.
    """
    stamps = pd.date_range(bar_open, periods=len(specs), freq=freq, tz="UTC")
    data: dict[str, Any] = {
        "timestamp": stamps,
        "open": [s[0] for s in specs],
        "high": [s[1] for s in specs],
        "low": [s[2] for s in specs],
        "close": [s[3] for s in specs],
        "volume": [100.0] * len(specs),
    }
    if ask_specs is not None:
        for index, name in enumerate(("open", "high", "low", "close")):
            data[f"ask_{name}"] = [spec[index] for spec in ask_specs]
    return pd.DataFrame(data)


def test_fill_bar_stop_touched_only_before_entry_survives_with_intrabar() -> None:
    """Opus #528 repro (synthetic): the fill bar's low touches the SL zone
    BEFORE the stop-entry trigger. With M1(15m) intrabar data the entry
    chronology is known, so the position must NOT stop out on the fill bar."""
    # Bar 1 (01:00): H1 range touches both the 105 entry and the 95 SL.
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar
        (100.0, 106.0, 94.0, 105.5),  # 1: fill bar — SL zone AND trigger
        (105.5, 105.7, 105.3, 105.5),  # 2
        (105.5, 105.7, 105.3, 105.5),  # 3
    ]
    data = _frame(bars)
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            # SL zone touched first, entry level NOT yet reached.
            (100.0, 104.0, 94.0, 100.0),
            # Entry stop 105 triggers here.
            (100.0, 106.0, 99.5, 105.5),
            # After the fill: stays well above the 95 stop.
            (105.5, 106.0, 105.0, 105.8),
            (105.8, 106.0, 105.2, 105.6),
        ],
    )
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, sl_price=95.0)},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.meta["entry_fill"]["order_type"] == "stop"
    assert trade.meta["exit_reason"] == "end_of_data", (
        "the SL touch precedes the entry trigger on the M1 path; the "
        "pessimistic whole-bar stop-out must not fire"
    )
    assert result.stats["pending_entry_fill_bar_fallback"] == 0


def test_fill_bar_stop_touched_after_entry_still_stops_with_intrabar() -> None:
    """Same setup, but the SL zone is touched AFTER the trigger sub-bar:
    the chronological exit is a real stop_loss on the fill bar."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (100.0, 106.0, 94.0, 95.5),
        (95.5, 95.7, 95.3, 95.5),
        (95.5, 95.7, 95.3, 95.5),
    ]
    data = _frame(bars)
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            # Entry stop 105 triggers first.
            (100.0, 106.0, 99.5, 105.5),
            # Then the bar trades down through the 95 stop.
            (105.5, 105.8, 94.0, 95.0),
            (95.0, 95.5, 94.5, 95.2),
            (95.2, 95.5, 95.0, 95.3),
        ],
    )
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, sl_price=95.0)},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.meta["exit_reason"] == "stop_loss"
    assert trade.exits[-1].price == pytest.approx(95.0)
    assert result.stats["pending_entry_fill_bar_fallback"] == 0


def test_fill_bar_without_intrabar_keeps_pessimistic_fallback_and_counts() -> None:
    """No intrabar data: the whole-bar check stays (documented pessimistic
    fallback) and the trade is counted in the fallback stat."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (100.0, 106.0, 94.0, 105.5),
        (105.5, 105.7, 105.3, 105.5),
        (105.5, 105.7, 105.3, 105.5),
    ]
    data = _frame(bars)
    result = _run(data, {0: _entry_stop_fields(105.0, sl_price=95.0)})

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.meta["exit_reason"] == "stop_loss"
    assert trade.exits[-1].price == pytest.approx(95.0)
    assert result.stats["pending_entry_fill_bar_fallback"] == 1


def test_fill_bar_fallback_counted_when_intrabar_requested_but_absent() -> None:
    """``modeling_resolution`` set but no intrabar frame: same fallback,
    same count, and the trade carries the same_bar_priority audit flag."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (100.0, 106.0, 99.0, 105.5),  # only SL side touched, no TP
        (105.5, 105.7, 105.3, 105.5),
        (105.5, 105.7, 105.3, 105.5),
    ]
    data = _frame(bars)
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, sl_price=95.0, tp_price=200.0)},
        modeling_resolution="15m",
        intrabar=None,
    )

    assert len(result.trades) == 1
    assert result.stats["pending_entry_fill_bar_fallback"] == 1


def test_fill_bar_unpriced_intrabar_window_falls_back_and_counts() -> None:
    """The entry triggers at the open (gap-through) but every eligible
    intrabar sub-bar is unpriced: the post-entry window cannot order
    anything, so the documented pessimistic whole-bar fallback runs —
    counted — and the fill-bar SL still fires."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar
        (106.0, 106.5, 94.0, 105.5),  # 1: gaps through 105 at the open; SL zone inside
        *_flat_bars(2),
    ]
    data = _frame(bars)
    nan = float("nan")
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [(nan, nan, nan, nan)] * 4,
    )
    result = _run(
        data,
        {0: _entry_stop_fields(105.0, sl_price=95.0)},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert len(result.trades) == 1
    assert result.trades[0].meta["exit_reason"] == "stop_loss"
    assert result.stats["pending_entry_fill_bar_fallback"] == 1


def test_two_sided_gap_fill_scopes_fill_bar_check_with_intrabar() -> None:
    """Two-sided gap-through fill on the ask open with intrabar data: the
    entry triggers at the bar open, so the fill-bar SL/TP re-check is scoped
    from ``trigger_time`` and the pessimistic whole-bar fallback is NOT
    counted. A post-entry sub-bar trades through the SL, so the scoped
    re-check must produce a real stop_loss on the fill bar."""
    bars = [*_flat_bars(2), (106.0, 107.0, 105.5, 106.5), *_flat_bars(3)]
    data = _frame(bars, two_sided=True)
    # The fill bar is index 2 -> 2024-01-01 02:00. The third sub-bar's low
    # (99.0) crosses the sl_price of 100 AFTER the open fill — the scoped
    # re-check has to see it and stop the trade out at the stop.
    intrabar = _m1_subbars(
        "2024-01-01 02:00",
        [
            (106.5, 106.8, 106.2, 106.6),
            (106.6, 106.9, 106.3, 106.7),
            (106.7, 106.8, 99.0, 105.0),
            (105.0, 105.5, 104.8, 105.2),
        ],
    )
    result = _run(
        data,
        {0: _entry_stop_fields(105.0)},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(106.5)
    assert trade.meta["entry_fill"]["trigger_time"] == (
        data.iloc[2]["timestamp"].isoformat()
    )
    assert trade.meta["exit_reason"] == "stop_loss"
    assert trade.exits[-1].price == pytest.approx(100.0)
    assert result.stats["pending_entry_fill_bar_fallback"] == 0


def test_two_sided_gap_fill_scopes_short_fill_bar_check_with_intrabar() -> None:
    """SHORT mirror: the fill-bar re-check resolves exits on the ASK side of
    the intrabar rows. The bid sub-bars never reach the 110 stop while one
    ask sub-bar spikes through it — a bid-side resolution would miss the
    stop-out entirely."""
    bars = [*_flat_bars(2), (94.0, 96.0, 93.0, 94.5), *_flat_bars(3)]
    data = _frame(bars, two_sided=True)
    intrabar = _m1_subbars(
        "2024-01-01 02:00",
        [
            (94.0, 94.4, 93.8, 94.2),
            (94.2, 94.5, 94.0, 94.3),
            (94.3, 94.6, 94.1, 94.4),
            (94.4, 94.7, 94.2, 94.5),
        ],
        ask_specs=[
            (94.5, 94.9, 94.3, 94.7),
            (94.7, 111.0, 94.5, 110.6),  # ask spikes through the 110 SL
            (94.9, 95.1, 94.6, 94.9),
            (95.0, 95.2, 94.7, 95.0),
        ],
    )
    result = _run(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 95.0, "sl_price": 110.0}},
        direction="SHORT",
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(94.0)
    assert trade.meta["entry_fill"]["trigger_time"] == (
        data.iloc[2]["timestamp"].isoformat()
    )
    assert trade.meta["exit_reason"] == "stop_loss"
    assert trade.exits[-1].price == pytest.approx(110.0)
    assert result.stats["pending_entry_fill_bar_fallback"] == 0


# ─── exits signal cancels a resting entry (#528) ────────────────────────────


def test_exits_signal_cancels_a_resting_pending_entry() -> None:
    bars = [
        *_flat_bars(1),  # 0: entry signal, stop rests unfilled
        *_flat_bars(2),  # 1-2: still flat
        *_flat_bars(1, price=104.0),  # 3: exits signal bar
        (106.0, 108.0, 105.5, 107.0),  # 4: would have filled the 105 stop
        *_flat_bars(2),
    ]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = _signal_frame(df, signal_bars={0: _entry_stop_fields(105.0)})
        signals.loc[3, "exits"] = True
        return signals

    engine = TradeEngine(_config(), symbol="TEST")
    result = engine.run(data, strategy_fn)

    assert result.trades == []
    stats = result.stats["pending_entry_orders"]
    assert stats["cancelled"] == 1
    assert stats["filled"] == 0


def test_exits_signal_keeps_a_pending_created_on_the_same_bar() -> None:
    """Same-bar entry+exit: the just-created pending order is not "resting"
    yet — only orders resting from earlier bars are cancelled (parity with
    live, which cancels working orders before submitting the bar's intents)."""
    bars = [
        *_flat_bars(1),  # 0: entries AND exits on the same bar
        (106.0, 108.0, 105.5, 107.0),  # 1: would fill the 105 stop
        *_flat_bars(2),
    ]
    data = _frame(bars)

    def strategy_fn(df: pd.DataFrame, params: dict):
        signals = _signal_frame(df, signal_bars={0: _entry_stop_fields(105.0)})
        signals.loc[0, "exits"] = True
        return signals

    engine = TradeEngine(_config(), symbol="TEST")
    result = engine.run(data, strategy_fn)

    assert len(result.trades) == 1
    assert result.stats["pending_entry_orders"]["filled"] == 1
    assert result.stats["pending_entry_orders"]["cancelled"] == 0


# ─── mid-bar entry_expiry_time (#528) ───────────────────────────────────────


def test_entry_expiry_time_inside_bar_excludes_the_bar_without_intrabar() -> None:
    """``entry_expiry_time`` falls inside the would-be fill bar: without
    intrabar data the bar is excluded (documented decision — the pre-expiry
    part of the bar cannot be isolated), and the order counts as expired."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar (00:00-01:00)
        (100.0, 106.0, 99.5, 105.5),  # 1: 01:00-02:00, expiry at 01:30
        *_flat_bars(2),
    ]
    data = _frame(bars)
    result = _run(
        data,
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-01T01:30:00+00:00"
            )
        },
    )

    assert result.trades == []
    stats = result.stats["pending_entry_orders"]
    assert stats["expired"] == 1
    assert stats["filled"] == 0


def test_entry_expiry_time_mid_bar_fills_on_pre_expiry_intrabar_trigger() -> None:
    """With intrabar data, a trigger strictly before ``entry_expiry_time``
    still fills; the expiry bound clips the eligible window, not the bar."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar (00:00-01:00)
        (100.0, 106.0, 99.5, 105.5),  # 1: 01:00-02:00, expiry at 01:45
        *_flat_bars(2),
    ]
    data = _frame(bars)
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (100.0, 104.0, 99.5, 100.5),   # 01:00-01:15: no trigger
            (100.5, 106.0, 100.0, 105.5),  # 01:15-01:30: triggers (before 01:45)
            (105.5, 106.0, 105.0, 105.8),  # 01:30-01:45
            (105.8, 106.0, 105.2, 105.6),  # 01:45-02:00: after expiry
        ],
    )
    result = _run(
        data,
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-01T01:45:00+00:00"
            )
        },
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert len(result.trades) == 1
    assert result.trades[0].meta["entry_fill"]["order_type"] == "stop"
    assert result.stats["pending_entry_orders"]["filled"] == 1


def test_entry_expiry_time_mid_bar_drops_post_expiry_intrabar_trigger() -> None:
    """The trigger only exists AFTER ``entry_expiry_time``: the order must
    expire without filling even though the H1 bar touched the level."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar (00:00-01:00)
        (100.0, 106.0, 99.5, 105.5),  # 1: 01:00-02:00, expiry at 01:15
        *_flat_bars(2),
    ]
    data = _frame(bars)
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (100.0, 104.0, 99.5, 100.5),   # 01:00-01:15: no trigger
            (100.5, 106.0, 100.0, 105.5),  # 01:15-01:30: triggers AFTER expiry
            (105.5, 106.0, 105.0, 105.8),
            (105.8, 106.0, 105.2, 105.6),
        ],
    )
    result = _run(
        data,
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-01T01:15:00+00:00"
            )
        },
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    assert result.trades == []
    stats = result.stats["pending_entry_orders"]
    assert stats["expired"] == 1
    assert stats["filled"] == 0


def test_entry_expiry_time_equal_to_bar_open_expires_without_fill() -> None:
    """``entry_expiry_time`` exactly at a bar's open: the order dies AT that
    instant, so the bar has no pre-expiry part — it expires with zero
    fills even though the bar touches the level."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar (00:00-01:00)
        (100.0, 106.0, 99.5, 105.5),  # 1: 01:00-02:00, expiry AT 01:00 open
        *_flat_bars(2),
    ]
    data = _frame(bars)
    result = _run(
        data,
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-01T01:00:00+00:00"
            )
        },
    )

    assert result.trades == []
    stats = result.stats["pending_entry_orders"]
    assert stats["expired"] == 1
    assert stats["filled"] == 0


def test_entry_expiry_time_inside_last_bar_excludes_it_without_intrabar() -> None:
    """``entry_expiry_time`` inside the FINAL bar: there is no next bar to
    bound the window, but the nominal bar end (last observed spacing) still
    clips it — without intrabar data the bar is excluded and the order
    expires instead of filling past its expiry instant."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar (00:00-01:00)
        *_flat_bars(1),             # 1: 01:00-02:00
        (100.0, 106.0, 99.5, 105.5),  # 2: LAST bar 02:00-03:00, expiry 02:30
    ]
    data = _frame(bars)
    result = _run(
        data,
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-01T02:30:00+00:00"
            )
        },
    )

    assert result.trades == []
    stats = result.stats["pending_entry_orders"]
    assert stats["expired"] == 1
    assert stats["filled"] == 0


def test_entry_expiry_time_after_last_bar_still_fills() -> None:
    """An expiry beyond the data end must NOT clip the last bar: the nominal
    boundary keeps "expires inside this bar" distinct from "expires after
    the run", so a triggered last-bar fill still happens."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal bar (00:00-01:00)
        *_flat_bars(1),             # 1: 01:00-02:00
        (100.0, 106.0, 99.5, 105.5),  # 2: LAST bar 02:00-03:00, expiry next day
    ]
    data = _frame(bars)
    result = _run(
        data,
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-02T00:00:00+00:00"
            )
        },
    )

    assert len(result.trades) == 1
    assert result.stats["pending_entry_orders"]["filled"] == 1


# ─── one-sided spread_price_col trigger (#528) ──────────────────────────────


def test_buy_stop_triggers_on_bid_plus_spread_price_col() -> None:
    """One-sided frame with ``spread_price_col``: the buy stop triggers on
    the DERIVED ask (bid + spread), not the bare bid high."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),  # 0: signal
        (100.0, 100.4, 99.9, 100.2),  # 1: bid high 100.4 < 100.6, ask 100.9 >= 100.6
        *_flat_bars(2),
    ]
    stamps = pd.date_range("2024-01-01", periods=len(bars), freq="h", tz="UTC")
    data = pd.DataFrame(
        {
            "timestamp": stamps,
            "open": [b[0] for b in bars],
            "high": [b[1] for b in bars],
            "low": [b[2] for b in bars],
            "close": [b[3] for b in bars],
            "volume": [1000.0] * len(bars),
            "spread": [0.5] * len(bars),
        }
    )
    result = _run(
        data,
        {0: _entry_stop_fields(100.6, sl_price=95.0)},
        parameters={"fees": "zero", "slippage": "none", "spread_price_col": "spread"},
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    # Buy stop fills at the level on the ask side; the bid never reached it.
    assert trade.entry_price == pytest.approx(100.6)
    assert result.stats["pending_entry_orders"]["filled"] == 1


# ─── stats contract parity (#528) ────────────────────────────────────────────


def test_pending_entry_stats_keys_match_contract() -> None:
    """The engine publishes exactly ``PENDING_ENTRY_STAT_KEYS``: the
    multi-symbol adapter sums only those keys, so a new lifecycle outcome
    must land in the contract tuple first or it would be dropped silently
    on multi-symbol runs."""
    bars = [*_flat_bars(3), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    result = _run(_frame(bars), {0: _entry_stop_fields(105.0)})

    assert set(result.stats["pending_entry_orders"]) == set(
        contract.PENDING_ENTRY_STAT_KEYS
    )


# ─── entry_fill.price_side names the price a pending fill was formed from (#533)


def test_market_entry_labels_the_open() -> None:
    result = _run(_frame(_flat_bars(6)), {0: {"sl_price": 95.0}})

    assert result.trades[0].meta["entry_fill"]["price_side"] == "open"


def test_buy_stop_intrabar_level_fill_is_labelled_stop() -> None:
    bars = [*_flat_bars(3), (100.0, 106.0, 99.8, 100.5), *_flat_bars(3)]
    result = _run(_frame(bars), {0: _entry_stop_fields(105.0)})

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.meta["entry_fill"]["price_side"] == "stop"


def test_sell_stop_intrabar_level_fill_is_labelled_stop() -> None:
    bid = [*_flat_bars(3), (100.0, 100.2, 99.4, 100.0), *_flat_bars(2)]
    result = _run(
        _frame(bid, two_sided=True),
        {0: {"entry_order_type": "stop", "entry_price": 99.6, "sl_price": 104.0}},
        direction="SHORT",
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(99.6)
    assert trade.meta["entry_fill"]["price_side"] == "stop"


def test_stop_gap_through_open_fill_is_labelled_open() -> None:
    bars = [*_flat_bars(2), (106.0, 107.0, 105.5, 106.5), *_flat_bars(2)]
    result = _run(_frame(bars), {0: _entry_stop_fields(105.0)})

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(106.0)
    assert trade.meta["entry_fill"]["price_side"] == "open"


def test_stop_open_exactly_on_the_level_is_labelled_open() -> None:
    """Open == level is a gap-through open fill by the engine's own
    ``>=`` rule: the label follows the rule, never the price equality."""
    bars = [*_flat_bars(2), (105.0, 106.0, 104.8, 105.5), *_flat_bars(2)]
    result = _run(_frame(bars), {0: _entry_stop_fields(105.0)})

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.meta["entry_fill"]["price_side"] == "open"


def test_buy_limit_level_fill_is_labelled_limit() -> None:
    bars = [*_flat_bars(2), (100.0, 100.3, 94.0, 99.0), *_flat_bars(3)]
    result = _run(
        _frame(bars),
        {0: {"entry_order_type": "limit", "entry_price": 95.0, "sl_price": 90.0}},
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(95.0)
    assert trade.meta["entry_fill"]["price_side"] == "limit"


def test_sell_limit_level_fill_is_labelled_limit() -> None:
    bars = [*_flat_bars(2), (100.0, 100.7, 99.8, 100.2), *_flat_bars(2)]
    result = _run(
        _frame(bars),
        {0: {"entry_order_type": "limit", "entry_price": 100.5, "sl_price": 105.0}},
        direction="SHORT",
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(100.5)
    assert trade.meta["entry_fill"]["price_side"] == "limit"


def test_limit_open_better_than_level_fill_is_labelled_open() -> None:
    bars = [*_flat_bars(2), (94.0, 96.0, 93.0, 95.5), *_flat_bars(2)]
    result = _run(
        _frame(bars),
        {0: {"entry_order_type": "limit", "entry_price": 95.0, "sl_price": 90.0}},
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(94.0)
    assert trade.meta["entry_fill"]["price_side"] == "open"


@pytest.mark.parametrize(
    ("sub_bars", "expected_price", "expected_side"),
    [
        # The pre-expiry sub-bar opens through the stop: open fill.
        ([(106.0, 107.0, 105.5, 106.5), (106.5, 107.0, 106.0, 106.8)], 106.0, "open"),
        # The pre-expiry sub-bar touches the stop intrabar: level fill.
        ([(100.0, 106.0, 99.5, 105.5), (105.5, 106.0, 105.0, 105.8)], 105.0, "stop"),
    ],
)
def test_expiry_clipped_stop_fill_is_labelled_by_its_sub_bar(
    sub_bars: list[tuple[float, float, float, float]],
    expected_price: float,
    expected_side: str,
) -> None:
    """The expiry-clipped fill path forms its price on the triggering
    sub-bar, so the label follows that sub-bar's open/level rule."""
    bars = [(100.0, 100.2, 99.8, 100.0), (100.0, 107.0, 99.5, 105.5), *_flat_bars(2)]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [*sub_bars, (105.8, 106.0, 105.2, 105.6), (105.6, 106.0, 105.2, 105.6)],
    )
    result = _run(
        _frame(bars),
        {
            0: _entry_stop_fields(
                105.0, entry_expiry_time="2024-01-01T01:45:00+00:00"
            )
        },
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(expected_price)
    assert trade.meta["entry_fill"]["price_side"] == expected_side


@pytest.mark.parametrize(
    ("order_type", "direction", "trigger_open", "expected"),
    [
        ("stop", "LONG", 105.0, "open"),
        ("stop", "LONG", 104.9, "stop"),
        ("stop", "SHORT", 95.0, "open"),
        ("stop", "SHORT", 95.1, "stop"),
        ("limit", "LONG", 95.0, "open"),
        ("limit", "LONG", 95.1, "limit"),
        ("limit", "SHORT", 95.0, "open"),
        ("limit", "SHORT", 94.9, "limit"),
        # Stop-limit: the open fills only when it gapped through the stop AND
        # the limit is marketable there; otherwise the order rests at its limit.
        ("stop_limit", "LONG", 105.0, "open"),
        ("stop_limit", "LONG", 104.0, "limit"),
        ("stop_limit", "LONG", 106.5, "limit"),
        ("stop_limit", "SHORT", 95.0, "open"),
        ("stop_limit", "SHORT", 96.0, "limit"),
        ("stop_limit", "SHORT", 93.5, "limit"),
    ],
)
def test_pending_entry_price_side_follows_the_fill_price_rules(
    order_type: str, direction: str, trigger_open: float, expected: str
) -> None:
    """The label mirrors the open-vs-level decision of the fill price rules
    (``_pending_stop_fill_price`` / ``_pending_stop_limit_fill_price``)."""
    long_ = direction == "LONG"
    if order_type == "stop_limit":
        stop, limit = (105.0, 106.0) if long_ else (95.0, 94.0)
    elif order_type == "stop":
        stop, limit = 105.0 if long_ else 95.0, None
    else:
        stop, limit = None, 95.0
    order = Order(
        symbol="TEST",
        direction=direction,
        order_type=OrderType(order_type),
        created_index=0,
        created_time="2024-01-01T00:00:00+00:00",
        quantity=1.0,
        stop_price=stop,
        limit_price=limit,
    )

    fills_at_open = TradeEngine._pending_entry_fills_at_open(order, trigger_open)
    label = (
        "open" if fills_at_open else TradeEngine._pending_entry_level_side(order)
    )
    assert label == expected


# ─── MAE/MFE of a mid-bar pending fill start at the trigger (#533) ───────────
#
# Reporting only: every price/quantity/pnl below is asserted next to the
# excursion and equals what the engine booked before #533 (P&L unchanged).


def test_stop_fill_bar_mae_ignores_the_pre_trigger_sub_bars() -> None:
    """The first sub-bar trades down to 94 BEFORE the 105 stop triggers. With
    M1 data MAE counts only the trigger sub-bar onward (low 99.5), not 94."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (100.0, 106.0, 94.0, 105.5),
        (105.5, 105.7, 105.3, 105.5),
        (105.5, 105.7, 105.3, 105.5),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (100.0, 104.0, 94.0, 100.0),
            (100.0, 106.0, 99.5, 105.5),
            (105.5, 106.0, 105.0, 105.8),
            (105.8, 106.0, 105.2, 105.6),
        ],
    )
    result = _run(
        _frame(bars),
        {0: _entry_stop_fields(105.0, sl_price=95.0)},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    trade = result.trades[0]
    # P&L side: identical to the pre-fix run.
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.quantity == pytest.approx(100.0)
    assert trade.pnl == pytest.approx(50.0)
    assert trade.meta["exit_reason"] == "end_of_data"
    # Reporting side: (99.5 - 105) * 100, not (94 - 105) * 100.
    assert trade.mae == pytest.approx(-550.0)
    assert trade.mfe == pytest.approx(100.0)


def test_first_sub_bar_level_fill_scopes_excursion_to_the_sub_bars() -> None:
    """A stop that triggers on the bar's FIRST sub-bar is a level fill stamped
    at the bar time. Its SL/TP re-check runs on the sub-bar extremes, so its
    MAE/MFE must use the same basis rather than the parent bar's cells. Here
    the parent bar's low cell (90) is below every sub-bar low (99)."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (104.0, 106.0, 90.0, 105.5),
        (105.5, 105.7, 105.3, 105.5),
        (105.5, 105.7, 105.3, 105.5),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (104.0, 106.0, 99.0, 105.5),
            (105.5, 106.0, 105.0, 105.8),
            (105.8, 106.0, 105.2, 105.6),
            (105.6, 105.9, 105.3, 105.5),
        ],
    )
    result = _run(
        _frame(bars),
        {0: _entry_stop_fields(105.0, sl_price=95.0)},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    trade = result.trades[0]
    assert trade.meta["entry_fill"]["price_side"] == "stop"
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.meta["exit_reason"] == "end_of_data"
    # (99 - 105) * 100 from the sub-bars, not (90 - 105) * 100 from the cell.
    assert trade.mae == pytest.approx(-600.0)


def test_limit_fill_bar_mfe_ignores_the_pre_trigger_sub_bars() -> None:
    """The first sub-bar spikes to 108 BEFORE the 100 buy-limit fills."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (103.0, 108.0, 99.5, 102.0),
        (102.0, 102.5, 101.5, 102.0),
        (102.0, 102.5, 101.5, 102.0),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (103.0, 108.0, 101.0, 102.0),
            (102.0, 102.5, 99.5, 101.0),
            (101.0, 103.0, 100.5, 102.0),
            (102.0, 104.0, 101.0, 103.0),
        ],
    )
    fields = {"entry_order_type": "limit", "entry_price": 100.0, "sl_price": 95.0}
    result = _run(
        _frame(bars), {0: fields}, modeling_resolution="15m", intrabar=intrabar
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(100.0)
    assert trade.quantity == pytest.approx(200.0)
    assert trade.pnl == pytest.approx(400.0)
    assert trade.meta["entry_fill"]["price_side"] == "limit"
    # (104 - 100) * 200 after the trigger, not (108 - 100) * 200.
    assert trade.mfe == pytest.approx(800.0)
    assert trade.mae == pytest.approx(-100.0)

    # Without intrabar data nothing can place the trigger: the documented
    # whole-bar behaviour stays (and so does every price/pnl figure).
    whole_bar = _run(_frame(bars), {0: fields})
    whole = whole_bar.trades[0]
    assert whole.mfe == pytest.approx(1600.0)
    assert whole.mae == pytest.approx(-100.0)
    assert (whole.entry_price, whole.quantity, whole.pnl) == (
        trade.entry_price,
        trade.quantity,
        trade.pnl,
    )


def test_short_stop_fill_bar_mae_ignores_the_pre_trigger_sub_bars() -> None:
    """SHORT sell-stop at 95: the first sub-bar spikes to 99 (adverse for a
    short) before the stop triggers, so that high is not the trade's MAE."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (100.0, 100.0, 93.0, 94.0),
        (94.0, 94.2, 93.8, 94.0),
        (94.0, 94.2, 93.8, 94.0),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (100.0, 100.0, 96.0, 97.0),
            (97.0, 97.5, 94.5, 95.0),
            (95.0, 95.5, 93.0, 94.0),
            (94.0, 94.5, 93.5, 94.0),
        ],
    )
    result = _run(
        _frame(bars),
        {0: {"entry_order_type": "stop", "entry_price": 95.0, "sl_price": 105.0}},
        direction="SHORT",
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(95.0)
    assert trade.quantity == pytest.approx(100.0)
    # Trigger sub-bar onward: highest 97.5 -> (95 - 97.5) * 100.
    assert trade.mae == pytest.approx(-250.0)
    assert trade.mfe == pytest.approx(200.0)


def test_fill_bar_stop_out_mfe_ignores_the_pre_trigger_sub_bars() -> None:
    """A fill-bar stop-out takes the scoped path too: MFE after the 100 limit
    fill is the 101 high, not the 108 the bar printed before the fill."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (103.0, 108.0, 94.0, 95.0),
        (95.0, 95.2, 94.8, 95.0),
        (95.0, 95.2, 94.8, 95.0),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (103.0, 108.0, 101.0, 102.0),
            (101.0, 101.0, 99.5, 100.5),
            (100.5, 101.0, 94.0, 95.0),
            (95.0, 95.5, 94.5, 95.0),
        ],
    )
    result = _run(
        _frame(bars),
        {0: {"entry_order_type": "limit", "entry_price": 100.0, "sl_price": 95.0}},
        modeling_resolution="15m",
        intrabar=intrabar,
    )

    trade = result.trades[0]
    assert trade.meta["exit_reason"] == "stop_loss"
    assert trade.entry_price == pytest.approx(100.0)
    assert trade.exits[-1].price == pytest.approx(95.0)
    assert trade.quantity == pytest.approx(200.0)
    assert trade.pnl == pytest.approx(-1000.0)
    # Stop-capped adverse side; favourable side starts at the trigger sub-bar
    # (high 101), not the 108 the bar printed before the fill.
    assert trade.mae == pytest.approx(-1000.0)
    assert trade.mfe == pytest.approx(200.0)


def test_gap_fill_bar_keeps_the_whole_bar_excursion_with_intrabar() -> None:
    """A gap-through fill exists from the bar's open, so the whole bar is
    post-entry: the excursion is unchanged by intrabar data."""
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (106.0, 109.0, 104.0, 107.0),
        (107.0, 107.2, 106.8, 107.0),
        (107.0, 107.2, 106.8, 107.0),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (106.0, 109.0, 105.5, 108.0),
            (108.0, 108.5, 104.0, 105.0),
            (105.0, 107.0, 104.5, 106.0),
            (106.0, 107.5, 105.5, 107.0),
        ],
    )
    fields = _entry_stop_fields(105.0, sl_price=100.0)
    scoped = _run(_frame(bars), {0: fields}, modeling_resolution="15m", intrabar=intrabar)
    whole = _run(_frame(bars), {0: fields})

    for result in (scoped, whole):
        trade = result.trades[0]
        assert trade.entry_price == pytest.approx(106.0)
        assert trade.meta["entry_fill"]["price_side"] == "open"
        assert trade.mfe == pytest.approx((109.0 - 106.0) * trade.quantity)
        assert trade.mae == pytest.approx((104.0 - 106.0) * trade.quantity)


def test_market_fill_bar_excursion_is_unchanged_by_intrabar_data() -> None:
    bars = [
        (100.0, 100.2, 99.8, 100.0),
        (100.0, 103.0, 98.0, 101.0),
        *_flat_bars(2, 101.0),
    ]
    intrabar = _m1_subbars(
        "2024-01-01 01:00",
        [
            (100.0, 100.5, 98.0, 99.0),
            (99.0, 103.0, 98.5, 102.0),
            (102.0, 102.5, 101.0, 101.5),
            (101.5, 102.0, 100.5, 101.0),
        ],
    )
    fields = {"sl_price": 90.0}
    scoped = _run(_frame(bars), {0: fields}, modeling_resolution="15m", intrabar=intrabar)
    whole = _run(_frame(bars), {0: fields})

    assert scoped.trades[0].mae == whole.trades[0].mae
    assert scoped.trades[0].mfe == whole.trades[0].mfe
    assert scoped.trades[0].mae == pytest.approx(-2.0 * scoped.trades[0].quantity)
    assert scoped.trades[0].mfe == pytest.approx(3.0 * scoped.trades[0].quantity)
