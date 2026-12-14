"""Boundaries of ``TradeEngine._pending_stop_limit_fill_price`` (#682).

A pending stop-limit entry on a bar fills at the bar's open when the open
gaps THROUGH the stop (``>=`` for a buy, ``<=`` for a sell — a price that
touches the stop exactly has triggered it) AND the limit is marketable at that
open (``<=`` limit for a buy, ``>=`` for a sell — the limit is the worst price
the order accepts, so an open exactly on it still fills). Otherwise the
resting limit keeps its limit price.

Each case below sits ON a level, with the one-tick-either-side neighbours.
On the stop legs a ``>=``/``<=`` flipped to ``>``/``<`` changes a returned
price, so those flips fail here. The limit legs cannot be told apart that way:
at ``open == limit`` the open fill and the limit fill are the same number, so
that boundary is pinned by value only (its ``<=``/``<`` mutant is equivalent).
"""

from __future__ import annotations

import pytest

from runner.engine import TradeEngine

TICK = 0.01


def _fill(direction: str, stop: float, limit: float, open_: float) -> float:
    return TradeEngine._pending_stop_limit_fill_price(direction, stop, limit, open_)


# ── LONG (buy stop-limit): stop above the market, limit is the max price ──────


def test_long_open_exactly_on_stop_gaps_through_and_fills_at_open() -> None:
    """``open >= stop``: touching the stop triggers it, and the limit (101)
    is marketable at the open, so the fill is the open (100), not the
    limit."""
    assert _fill("LONG", stop=100.0, limit=101.0, open_=100.0) == 100.0


def test_long_open_one_tick_below_stop_has_not_gapped_and_rests_at_limit() -> None:
    assert _fill("LONG", stop=100.0, limit=101.0, open_=100.0 - TICK) == 101.0


def test_long_open_one_tick_above_stop_gaps_through_and_fills_at_open() -> None:
    assert _fill("LONG", stop=100.0, limit=101.0, open_=100.0 + TICK) == 100.0 + TICK


def test_long_open_exactly_on_limit_fills_at_that_price() -> None:
    """``open <= limit`` with the open on the limit: marketable, fills at the
    open — numerically the limit (the two fills coincide, see module doc)."""
    assert _fill("LONG", stop=99.0, limit=100.0, open_=100.0) == 100.0


def test_long_open_one_tick_above_limit_is_not_marketable_and_rests_at_limit() -> None:
    """A buy must never fill above its limit: an ask open through the limit
    keeps the limit price instead of filling at the worse open."""
    assert _fill("LONG", stop=99.0, limit=100.0, open_=100.0 + TICK) == 100.0


def test_long_open_one_tick_below_limit_is_marketable_and_fills_at_open() -> None:
    assert _fill("LONG", stop=99.0, limit=100.0, open_=100.0 - TICK) == 100.0 - TICK


def test_long_stop_equal_to_limit_and_open_on_both_fills_at_open() -> None:
    assert _fill("LONG", stop=100.0, limit=100.0, open_=100.0) == 100.0


# ── SHORT (sell stop-limit): stop below the market, limit is the min price ────


def test_short_open_exactly_on_stop_gaps_through_and_fills_at_open() -> None:
    """``open <= stop``: touching the stop triggers it, and the limit (99) is
    marketable at the open (100 >= 99), so the fill is the open, not the
    limit."""
    assert _fill("SHORT", stop=100.0, limit=99.0, open_=100.0) == 100.0


def test_short_open_one_tick_above_stop_has_not_gapped_and_rests_at_limit() -> None:
    assert _fill("SHORT", stop=100.0, limit=99.0, open_=100.0 + TICK) == 99.0


def test_short_open_one_tick_below_stop_gaps_through_and_fills_at_open() -> None:
    assert _fill("SHORT", stop=100.0, limit=99.0, open_=100.0 - TICK) == 100.0 - TICK


def test_short_open_exactly_on_limit_fills_at_that_price() -> None:
    assert _fill("SHORT", stop=101.0, limit=100.0, open_=100.0) == 100.0


def test_short_open_one_tick_below_limit_is_not_marketable_and_rests_at_limit() -> None:
    """A sell must never fill below its limit: a bid open through the limit
    keeps the limit price instead of filling at the worse open."""
    assert _fill("SHORT", stop=101.0, limit=100.0, open_=100.0 - TICK) == 100.0


def test_short_open_one_tick_above_limit_is_marketable_and_fills_at_open() -> None:
    assert _fill("SHORT", stop=101.0, limit=100.0, open_=100.0 + TICK) == 100.0 + TICK


def test_short_stop_equal_to_limit_and_open_on_both_fills_at_open() -> None:
    assert _fill("SHORT", stop=100.0, limit=100.0, open_=100.0) == 100.0


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_fill_is_always_a_float(direction: str) -> None:
    assert isinstance(_fill(direction, stop=100, limit=100, open_=100), float)
