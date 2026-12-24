"""The recorded stops an exit could not put back (#770).

An exit on a protected Alpaca position cancels the bracket first. When the exit is then
refused, the recorded stop goes back - unless the market has moved through it, which the
broker refuses. These are the pure parts of what follows: the shape such a stop has in the
``exit_reprotection`` marker, and the two proofs that the market is through it. The broker
side lives in ``live_runner/alpaca_adapter.py::AlpacaLiveAdapter._settle_refused_stops``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

#: Marker key: the stops that still have to go back or be closed at market.
REFUSED_STOPS_KEY = "refused_stops"
#: Marker key: the market close submitted (or about to be) for those stops. Written before
#: the order is sent, so its client order id survives a crash at any point.
MARKET_CLOSE_KEY = "market_close"
#: Marker key: a restore that was never tried because the cancel had not settled.
DEFERRED_RESTORE_KEY = "deferred_restore"
#: Marker key: the shares an under-filled exit left are already part of the refused stops.
EXIT_SHORTFALL_COUNTED_KEY = "exit_shortfall_counted"

#: Alpaca, code 42210000: "stop price must be less than current price" for a sell stop,
#: the mirrored wording for a buy stop. Anything else is not proof.
_THROUGH_MARKET_REFUSAL = {
    "sell": re.compile(r"stop price must be less than (?:the )?current price", re.IGNORECASE),
    "buy": re.compile(r"stop price must be greater than (?:the )?current price", re.IGNORECASE),
}


#: Half of Alpaca's quantity step (1e-9): float noise is below it, a real residual is not.
_QTY_NOISE = 0.5e-9


class RefusedStop(NamedTuple):
    """One recorded stop, and the shares it was to protect, that is not at the broker.

    ``closing`` marks the stops the submitted market close covers.
    """

    stop_price: float
    stop_limit_price: float | None
    take_profit_price: float | None
    qty: float
    closing: bool = False


class StopPlacementFailure(NamedTuple):
    """Why a stop did not go back.

    ``definite`` is False when the order may still have reached the broker (a timeout):
    nothing may be sold beside it until the working book has been read again.
    """

    stop: RefusedStop
    definite: bool
    says_through: bool


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def refused_stop_from_levels(levels: Mapping[str, Any], qty: Any) -> RefusedStop | None:
    """The stop described by a protection plan's level keys, or ``None`` without one."""
    stop_price = _positive(levels.get("stop_price"))
    usable_qty = _positive(qty)
    if stop_price is None or usable_qty is None:
        return None
    return RefusedStop(
        stop_price=stop_price,
        stop_limit_price=_positive(levels.get("stop_limit_price")),
        take_profit_price=_positive(levels.get("take_profit_price")),
        qty=usable_qty,
    )


def refused_stop_rows(stops: Sequence[RefusedStop]) -> list[dict[str, Any]]:
    return [stop._asdict() for stop in stops]


def parse_refused_stops(marker: Mapping[str, Any]) -> list[RefusedStop]:
    """The marker's refused stops; empty when absent or when any row is unreadable.

    One bad row empties the list on purpose: the caller then replays the marker's full
    recorded protection instead of acting on part of it.
    """
    rows = marker.get(REFUSED_STOPS_KEY)
    if not isinstance(rows, list):
        return []
    stops: list[RefusedStop] = []
    for row in rows:
        stop = (
            refused_stop_from_levels(row, row.get("qty")) if isinstance(row, Mapping) else None
        )
        if stop is None:
            return []
        stops.append(stop._replace(closing=row.get("closing") is True))
    return stops


def released_stop_qty(marker: Mapping[str, Any]) -> float:
    """The shares under a stop when the exit released its protection.

    The recorded position when no stop quantity is readable.
    """
    rows = marker.get("protection")
    stops = [
        _positive(row.get("qty")) or 0.0
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, Mapping) and row.get("kind") == "stop"
    ]
    return sum(stops) or _positive(marker.get("position_qty")) or 0.0


def marker_levels_are_single(marker: Mapping[str, Any]) -> bool:
    """Whether the marker's own levels name every kind of protection it recorded.

    A kind whose orders sat at different prices leaves its level empty.
    """
    level_of = {"stop": "stop_price", "tp": "take_profit_price"}
    rows = marker.get("protection")
    kinds = [
        row.get("kind")
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, Mapping)
    ]
    return all(
        kind in level_of and _positive(marker.get(level_of[kind])) is not None for kind in kinds
    )


def exit_shortfall(
    marker: Mapping[str, Any], stops: Sequence[RefusedStop], *, exit_filled: float
) -> float:
    """Shares the finished exit planned to sell and did not, and no refused stop names.

    Never more than the released protection covered: other bare shares on the symbol are
    not this exit's.
    """
    unsold = (_positive(marker.get("exit_qty")) or 0.0) - exit_filled
    unnamed = released_stop_qty(marker) - exit_filled - sum(stop.qty for stop in stops)
    return max(min(unsold, unnamed), 0.0)


def add_refused_stop(stops: Sequence[RefusedStop], extra: RefusedStop) -> list[RefusedStop]:
    """``stops`` with ``extra``, as one stop when a stop at the same levels is there."""
    for index, stop in enumerate(stops):
        if stop[:3] == extra[:3]:
            merged = stop._replace(qty=stop.qty + extra.qty)
            return [*stops[:index], merged, *stops[index + 1 :]]
    return [*stops, extra]


def stop_is_through_market(side: str, stop_price: float, *, bid: float, ask: float) -> bool:
    """Whether a reducing ``side`` stop at ``stop_price`` would already have triggered."""
    return stop_price >= bid if side == "sell" else stop_price <= ask


def refusal_says_through_market(error: BaseException, side: str) -> bool:
    """Whether the broker refused a stop for being on the wrong side of the market."""
    pattern = _THROUGH_MARKET_REFUSAL.get(side)
    return pattern is not None and pattern.search(str(error)) is not None


def reduce_closed_stops(stops: Sequence[RefusedStop], filled: float) -> list[RefusedStop]:
    """What is still owed after the market close filled ``filled`` shares."""
    owed: list[RefusedStop] = []
    left = filled
    for stop in stops:
        if stop.closing:
            taken = min(stop.qty, left)
            left -= taken
            stop = stop._replace(qty=stop.qty - taken, closing=False)
        if stop.qty > _QTY_NOISE:
            owed.append(stop)
    return owed
