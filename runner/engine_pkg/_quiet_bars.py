"""Find the bars of a run on which nothing can happen.

``TradeEngine.run`` walks bar by bar, but on most bars no signal fires, no
order rests and no stop or target is reached. On such a *quiet* bar the loop
only moves the mark, the open positions' MAE/MFE and one equity point, and all
three can be computed for a whole stretch at once with the same float
operations in the same order.

The index is deliberately narrow. :meth:`QuietBars.build` returns ``None`` for
every frame whose per-bar reads could refuse a cell or price another side
(non-float columns, an infinity, ``ask_*`` columns); the engine then keeps
walking every bar. NaN stays allowed: it is the missing-bar convention, and
its comparisons are ``False`` here exactly as in the per-bar code.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from shared.models import EquityPoint

_PRICE_COLUMNS = ("open", "high", "low", "close")
#: First window searched for a level touch; it doubles until one is found.
_FIRST_WINDOW = 32


class QuietBars:
    """Price extremes, marks and event bars of one run's frame."""

    __slots__ = ("_events", "_highs", "_lows", "_marks", "_times", "_touch_high", "_touch_low")

    def __init__(
        self,
        prices: dict[str, np.ndarray],
        times: list[str],
        event_bars: np.ndarray,
        warmup: np.ndarray | None,
    ) -> None:
        self._highs = prices["high"]
        self._lows = prices["low"]
        # An open beyond a level is a gap exit even when a damaged bar's
        # high/low does not contain its open; ``fmax`` skips a NaN side.
        self._touch_high = np.fmax(prices["high"], prices["open"])
        self._touch_low = np.fmin(prices["low"], prices["open"])
        closes = prices["close"]
        if warmup is not None:
            # The engine never reads a warm-up bar, so no mark comes from one.
            closes = np.where(warmup, np.nan, closes)
        self._marks = pd.Series(closes).ffill().to_numpy()
        self._times = times
        self._events = event_bars

    @classmethod
    def build(
        cls,
        frame: pd.DataFrame,
        times: list[str] | None,
        fired: np.ndarray,
        warmup: np.ndarray | None,
    ) -> QuietBars | None:
        """The index, or ``None`` when the frame needs the per-bar reads."""
        if times is None or any(str(c).startswith("ask_") for c in frame.columns):
            return None
        prices: dict[str, np.ndarray] = {}
        for column in _PRICE_COLUMNS:
            if frame[column].dtype != np.dtype("float64"):
                return None
            values = frame[column].to_numpy()
            if np.isinf(values).any():
                return None
            prices[column] = values
        events = fired if warmup is None else fired | warmup
        return cls(prices, times, np.flatnonzero(events), warmup)

    def stretch_end(self, start: int, limit: int, positions: Sequence[Any]) -> int:
        """First bar in ``[start, limit]`` the engine has to process itself."""
        at = int(np.searchsorted(self._events, start))
        if at < len(self._events):
            limit = min(limit, int(self._events[at]))
        if limit <= start or not positions:
            return limit
        below, above = _levels(positions)
        low, high = start, start
        width = _FIRST_WINDOW
        while low < limit:
            high = min(limit, low + width)
            hit = (self._touch_low[low:high] <= below) | (self._touch_high[low:high] >= above)
            first = int(hit.argmax())
            if hit[first]:
                return low + first
            low, width = high, width * 2
        return limit

    def widen_excursions(self, start: int, end: int, positions: Sequence[Any]) -> None:
        """MAE/MFE over ``[start, end)``: the extreme bar decides both."""
        high = float(np.fmax.reduce(self._highs[start:end]))
        low = float(np.fmin.reduce(self._lows[start:end]))
        for position in positions:
            entry, qty = position.entry_price, position.remaining_qty
            if position.direction == "LONG":
                favorable, adverse = (high - entry) * qty, (low - entry) * qty
            else:
                favorable, adverse = (entry - low) * qty, (entry - high) * qty
            # Argument order matters: a NaN second argument loses.
            position.mfe = max(position.mfe, favorable)
            position.mae = min(position.mae, adverse)

    def mark_after(self, end: int, previous: float | None) -> float | None:
        """The last valid close once bar ``end - 1`` has been seen."""
        mark = float(self._marks[end - 1])
        return previous if math.isnan(mark) else mark

    def equity_points(
        self, start: int, end: int, cash: float, positions: Sequence[Any]
    ) -> list[EquityPoint]:
        """One point per bar of ``[start, end)``; ``cash`` excludes open PnL."""
        times = self._times[start:end]
        if not positions:
            equity = round(float(cash + 0.0), 2)
            return [EquityPoint(time=time, equity=equity) for time in times]
        marks = self._marks[start:end]
        total = np.zeros(end - start)
        for position in positions:
            if position.direction == "LONG":
                total += (marks - position.entry_price) * position.remaining_qty
            else:
                total += (position.entry_price - marks) * position.remaining_qty
        # No valid close yet: every position is marked at its entry.
        total[np.isnan(marks)] = 0.0
        return [
            EquityPoint(time=time, equity=round(value, 2))
            for time, value in zip(times, (cash + total).tolist(), strict=True)
        ]


def _levels(positions: Sequence[Any]) -> tuple[float, float]:
    """Price at/below and at/above which any open position could exit."""
    below, above = -np.inf, np.inf
    for position in positions:
        stop = position.stop_loss
        targets = [
            float(level["price"])
            for level in position.take_profit_levels
            if not bool(level.get("filled"))
        ]
        if position.direction == "LONG":
            if stop is not None:
                below = max(below, float(stop))
            above = min([above, *targets])
        else:
            if stop is not None:
                above = min(above, float(stop))
            below = max([below, *targets])
    return below, above
